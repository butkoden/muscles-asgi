import os
import io
import traceback
import logging
import inspect
from contextvars import ContextVar
from collections import OrderedDict
from typing import Any, cast

from muscles.core import NotFoundException, ApplicationException, ErrorException
from muscles.core import AttributeErrorException
from muscles.core import Dependency, inject, EventsStorageInterface
from muscles.core import BackendPipeline
from muscles.core import BaseResponse as CoreBaseResponse
from muscles.core import normalize_path, normalize_problem_payload
from .request import RequestMaker
from .response import MakeResponse, BaseResponse, Response
from muscles.asgi.asgi.routers import routes, itinerary
from urllib.parse import unquote

MAX_LINE = 64 * 1024
MAX_HEADERS = 100
TIMEOUT = 2
MAX_CONNECTIONS = 1000


class Transport:
    """
    Транспорт протокола стратегии
    """

    server: Any = None

    def __init__(self):
        pass

    def init_server(self, server):
        self.server = server

    async def execute(self, *args, **kwargs):
        raise NotImplementedError

    async def make_response(self, response, *args, **kwargs):
        raise NotImplementedError

    async def make_request(self, *args, **kwargs):
        raise NotImplementedError


class AsgiTransport(Transport):
    """
    Транспорт стратегии ASGI
    """

    def __init__(self):
        super().__init__()
        # The transport is shared by concurrent requests; ASGI callbacks must
        # therefore live in the current task context, not on the instance.
        self._request_context: ContextVar[tuple[Any, Any, Any] | None] = ContextVar(
            f"asgi_request_context_{id(self)}", default=None
        )

    def _asgi_headers(self, headers):
        encoded = []
        for key, value in headers:
            if isinstance(key, str):
                key = key.encode("latin-1")
            if isinstance(value, str):
                value = value.encode("latin-1")
            encoded.append((key, value))
        return encoded

    async def execute(self, *args, **kwargs):
        """
        Исполняем условия транспорта
        :param args:
        :param kwargs[environ]: Окружение запроса
        :param kwargs[start_response]: Метод для ответа
        :return:
        """
        scope = kwargs['scope']
        receive = kwargs['receive']
        send = kwargs['send']
        token = self._request_context.set((scope, receive, send))
        try:
            return await self.handler(scope, receive, send, otel_tracer=kwargs.get("otel_tracer"))
        finally:
            self._request_context.reset(token)

    async def handler(self, scope, receive, send, otel_tracer=None):
        """
        Обработчик транспорта

        :param scope: scope
        :param receive: receive
        :param send: Sender
        :return:
        """

        request = await self.make_request(scope, receive, send)

        if request is None:
            raise ApplicationException(status=400, reason='Bad request', body='Malformed request line')
        setattr(request, "otel_tracer", otel_tracer)
        return await self.server.handler(request)

    @inject(EventsStorageInterface)
    async def make_response(self, response: BaseResponse, evnetStorage: EventsStorageInterface | None = None):
        """
        Отправляем ответ
        :param response: объект ответа
        :param evnetStorage: EventsStorageInterface
        :return:
        """
        if evnetStorage is None:
            evnetStorage = Dependency.resolve(EventsStorageInterface)
        try:
            request_context = self._request_context.get()
            if request_context is None:
                raise RuntimeError("ASGI response is outside an active request context")
            scope, _receive, send = request_context
            if scope['type'] == 'lifespan':
                message = response.request.body if response.request is not None else None

                if message is not None and message['type'] == 'lifespan.startup':
                    self.server.logger.debug("ASGI lifespan startup")
                    await send({"type": "lifespan.startup.complete"})

                elif message is not None and message['type'] == 'lifespan.shutdown':
                    self.server.logger.debug("ASGI lifespan shutdown")
                    await send({"type": "lifespan.shutdown.complete"})
                    return

            elif scope['type'] == 'http':
                before_response = getattr(evnetStorage, "get", lambda _key: None)('before_response')
                if before_response:
                    for handler in before_response:
                        response = handler(response)

                # Обработка HTTP-запроса
                if scope['method'] == 'OPTIONS':
                    self._remember_response_status(response, status=204)
                    protocol_response = MakeResponse(response=response)
                    self.server.logger.debug("ASGI OPTIONS status=%s", protocol_response.status)
                    await send({
                        'type': 'http.response.start',
                        'status': 204,  # Нет контента
                        'headers': self._asgi_headers(protocol_response.headers),
                    })
                    await send({
                        'type': 'http.response.body',
                        'body': b'',
                    })
                else:
                    self._remember_response_status(response)
                    protocol_response = MakeResponse(response=response)
                    self.server.logger.debug("ASGI response status=%s", protocol_response.status)
                    await send({
                        'type': 'http.response.start',
                        'status': int(protocol_response.status),
                        'headers': self._asgi_headers(protocol_response.headers),
                    })
                    # Отправка тела ответа
                    await send({
                        'type': 'http.response.body',
                        'body': protocol_response.body,
                    })

            elif scope['type'] == 'websocket':
                # Обработка WebSocket-сообщений
                raise Exception('WebSocket not implemented')

        except Exception as ae:
            self.server.logger.exception("ASGI transport response error")
            raise ApplicationException(status=500, reason=ae, body=traceback.format_tb(ae.__traceback__))

    async def make_request(self, scope, receive, send):
        """
        Формируем обхект запроса на основании переменных запроса
        :param scope: scope
        :param receive: receive
        :param send: send
        :return: Request
        """
        try:
            requestMaker = RequestMaker(scope, receive)
            return await requestMaker.make()
        except ApplicationException as ae:
            self.server.logger.exception("ASGI request maker error")
            raise ApplicationException(status=500, reason=ae, body=traceback.format_tb(ae.__traceback__))
        except Exception as ae:
            self.server.logger.exception("ASGI request build error")
            raise ApplicationException(status=500, reason=ae, body=traceback.format_tb(ae.__traceback__))

    def _remember_response_status(self, response, status=None):
        request = getattr(response, "request", None)
        raw_status = status if status is not None else getattr(response, "status", None)
        if request is not None and raw_status is not None:
            try:
                setattr(request, "_muscles_response_status", int(raw_status))
            except (TypeError, ValueError):
                pass
        return response


class AsgiServer:
    """
    Объект сервера ASGI
    """

    __transport_class: type[Transport] = AsgiTransport
    __transport: Transport
    __host = 'localhost'
    __port = 80

    def __init__(self, host, port, error_handler, logger=None, debug=False):
        self.__host = host
        self.__port = port
        self.__error_handler = error_handler
        self.logger = logger or logging.getLogger("muscles.asgi")
        self.debug = debug
        self._route_cache = {}
        self._backend_pipeline = BackendPipeline()
        self.__controller_cache = OrderedDict()
        self.__controller_cache_size = 128

        self.__transport = self.__transport_class()
        self.__transport.init_server(self)

    @staticmethod
    def __is_stateful_controller(handler):
        controller = getattr(handler, 'controller', None)
        if controller is None:
            return False
        return bool(getattr(handler, 'stateful_controller', False) or getattr(controller, 'stateful_controller', False))

    def __get_controller_instance(self, handler):
        if not hasattr(handler, 'controller'):
            return None

        controller_class = handler.controller

        if self.__is_stateful_controller(handler):
            return controller_class()

        controller = self.__controller_cache.get(controller_class)
        if controller is not None:
            self.__controller_cache.move_to_end(controller_class)
            return controller

        controller = controller_class()
        self.__controller_cache[controller_class] = controller
        self.__controller_cache.move_to_end(controller_class)
        if len(self.__controller_cache) > self.__controller_cache_size:
            self.__controller_cache.popitem(last=False)

        return controller

    def init_transport(self, transport: type[Transport]):
        """
        Инициализируем транспортный протокол
        :param transport: Транспорт
        :return:
        """
        if (
            self.__transport is not None
            and self.__transport_class is transport
            and isinstance(self.__transport, transport)
        ):
            return
        self.__transport_class = transport
        self.__transport = transport()
        self.__transport.init_server(self)

    def execute(self, *args, **kwargs):
        """
        Метод исполнения протокола сервера
        :param args:
        :param kwargs:
        :return:
        """
        try:
            return self.__transport.execute(*args, **kwargs)
        except Exception as ex:
            self.logger.exception("ASGI execute error")
            return self.send_error(ex)

    def _to_protocol_response(
            self,
            response,
            request=None,
            status=200,
    ):
        if isinstance(response, BaseResponse):
            return response

        if isinstance(response, ApplicationException):
            return BaseResponse(
                status=response.status,
                body=response.body or {"error": str(response.reason)},
                request=request,
                content_type="application/problem+json",
            )

        if isinstance(response, BaseException) and hasattr(response, "status"):
            return BaseResponse(
                status=getattr(response, "status"),
                body=normalize_problem_payload(
                    response,
                    request=request,
                    include_trace=self.debug,
                ),
                request=request,
                content_type="application/problem+json",
            )

        if isinstance(response, str):
            return BaseResponse(
                status=status,
                body=response,
                request=request,
                content_type="text/html; charset=utf-8",
            )

        if isinstance(response, bytes):
            return BaseResponse(
                status=status,
                body=response,
                request=request,
                content_type="application/octet-stream",
            )

        if isinstance(response, dict):
            return BaseResponse(
                status=status,
                body=BaseResponse(
                    body=response,
                    request=request,
                ).make_body(),
                request=request,
                content_type="application/json; charset=utf-8",
            )

        if isinstance(response, list):
            return BaseResponse(
                status=status,
                body=BaseResponse(
                    body=response,
                    request=request,
                ).make_body(),
                request=request,
                content_type="application/json; charset=utf-8",
            )
        if isinstance(response, CoreBaseResponse):
            if response.redirect:
                return BaseResponse.redirect(response.redirect, status=response.status)
            headers = [(k, v) for k, v in (response.headers or {}).items()]
            return BaseResponse(
                status=response.status,
                body=response.body,
                headers=headers,
                request=request,
                content_type=response.content_type,
            )

        # Legacy path: keep transport-native serialization behavior.
        if isinstance(response, tuple):
            kwargs = {}
            status = status
            if len(response) >= 1:
                if isinstance(response[0], dict):
                    kwargs["body"] = BaseResponse(body=response[0], request=request).make_body()
                    kwargs["content_type"] = 'application/json; charset=utf-8'
                elif isinstance(response[0], list):
                    kwargs["body"] = BaseResponse(body=response[0], request=request).make_body()
                    kwargs["content_type"] = 'application/json; charset=utf-8'
                else:
                    kwargs["body"] = response[0]
            if len(response) >= 2:
                status = response[1]
            if len(response) >= 3:
                kwargs["headers"] = response[2]
            return BaseResponse(status=status, request=request, **kwargs)
        body = str(response) if isinstance(response, BaseException) else response
        return BaseResponse(status=status, body=body, request=request)

    async def handler(self, request):
        """
        Обработчик сервера
        :param request: Запрос к серверу
        :return:
        """
        if request.is_exception:
            return await self.send_error(request.exception, request)
        static = routes.get_current_static(request)
        if static:
            return await self.handle_static(static, request)
        else:
            return await self.handle_request(request)

    @inject(EventsStorageInterface)
    async def handle_request(self, request, evnetStorage: EventsStorageInterface | None = None):
        """
        Обработчик запроса к серверу
        :param request: Объект запроса
        :return:
        """
        if evnetStorage is None:
            evnetStorage = Dependency.resolve(EventsStorageInterface)
        dictionary = {}
        try:
            pre_route_resp = self._pre_route_checks(request, evnetStorage)
            if pre_route_resp is not None:
                return await self._make_response(pre_route_resp)

            dictionary = self._resolve_route(request)

        except ErrorException as ae:
            self.logger.exception("ASGI route resolution error")
            ae.body = traceback.format_tb(ae.__traceback__)
            return await self.send_error(ae, request)
        except ImportError as ae:
            self.logger.exception("ASGI import error")
            ae = ApplicationException(status=500, reason=ae, body=traceback.format_tb(ae.__traceback__))
            return await self.send_error(ae, request)
        except KeyError as ae:
            self.logger.exception("ASGI key error")
            ae = ApplicationException(status=500, reason=ae, body=traceback.format_tb(ae.__traceback__))
            return await self.send_error(ae, request)
        except Exception as ae:
            self.logger.exception("ASGI unexpected route error")
            ae = ApplicationException(status=500, reason=ae, body=traceback.format_tb(ae.__traceback__))
            return await self.send_error(ae, request)

        if request.route:
            return await self._trace_server_dispatch(
                request,
                lambda: self._dispatch_route(request, dictionary),
            )
        if self._has_matching_path(request.path):
            return await self._make_response(BaseResponse(status=404, body={}, request=request))
        return await self.send_error(NotFoundException(status=404, reason="Not Found"), request)

    async def _dispatch_route(self, request, dictionary):
        if request.route['redirect'] and request.route['redirect'] is not None:
            return await self._make_response(BaseResponse.redirect(request.route['redirect']))
        try:
            guard_response = await self._run_guards(request)
            if guard_response is not None:
                return await self._make_response(self._convert_response(guard_response, request=request))
            await self._run_security(request)
            handler_response = await self._call_route_handler(request, dictionary)
            response = self._convert_response(handler_response, request=request)
            return await self._make_response(response)
        except ApplicationException as ae:
            self.logger.exception("ASGI application exception")
            ae = ApplicationException(status=ae.status, reason=ae.reason, body=ae.body, traceback=traceback.format_tb(ae.__traceback__))
            return await self.send_error(ae, request)
        except ErrorException as ae:
            self.logger.exception("ASGI error exception")
            ae = ApplicationException(status=500, reason=ae, body=None, traceback=traceback.format_tb(ae.__traceback__))
            return await self.send_error(ae, request)
        except ImportError as ae:
            self.logger.exception("ASGI import exception")
            ae = ApplicationException(status=500, reason=ae, body=None, traceback=traceback.format_tb(ae.__traceback__))
            return await self.send_error(ae, request)
        except KeyError as ae:
            self.logger.exception("ASGI handler key error")
            if self._has_exception_mapping(ae, request):
                return await self.send_error(ae, request)
            ae = AttributeErrorException(status=500, reason="KeyError[%s]" % ae, body=None, traceback=traceback.format_tb(ae.__traceback__))
            return await self.send_error(ae, request)
        except Exception as ae:
            self.logger.exception("ASGI handler unexpected exception")
            if self._has_exception_mapping(ae, request):
                return await self.send_error(ae, request)
            ae = ApplicationException(status=500, reason=ae, body=None, traceback=traceback.format_tb(ae.__traceback__))
            return await self.send_error(ae, request)

    async def _trace_server_dispatch(self, request, callback):
        tracer = getattr(request, "otel_tracer", None)
        span = getattr(tracer, "span", None)
        if not callable(span):
            return await callback()

        with span("muscles.server.dispatch", **self._server_dispatch_attributes(request)) as span_attributes:
            result = await callback()
            status_code = getattr(request, "_muscles_response_status", None)
            self._set_span_attribute(span_attributes, "http.status_code", status_code)
            return result

    def _set_span_attribute(self, span, key: str, value):
        if value is None:
            return
        if isinstance(span, dict):
            span[key] = value
            return
        set_attribute = getattr(span, "set_attribute", None)
        if callable(set_attribute):
            set_attribute(key, value)

    def _server_dispatch_attributes(self, request):
        route = request.route or {}
        route_path = normalize_path(route.get("canonical_route") or route.get("route") or request.path)
        return {
            "muscles.app": self._request_app_name(request),
            "muscles.route.name": route.get("key"),
            "muscles.route.path": route_path,
            "muscles.transport": "asgi",
            "http.method": request.method,
            "http.route": route_path,
        }

    def _request_app_name(self, request):
        tracer_owner = getattr(request, "itinerary", None)
        app = getattr(tracer_owner, "_owner", None) or getattr(request, "app", None)
        if app is None:
            app = getattr(request, "container", None)
        if app is None:
            return None
        if isinstance(app, str):
            return app
        return app.__class__.__name__

    def _has_matching_path(self, path: str) -> bool:
        for instance in self._runtime_instances():
            route_node, _ = instance.match_with_params(path)
            if route_node is not None:
                return True
        return False

    async def _make_response(self, response):
        """
        Единая отправка ответа в транспорт.
        :param response: Ответ в формате BaseResponse
        :return:
        """
        return await self.__transport.make_response(response)

    def _pre_route_checks(self, request, evnetStorage: EventsStorageInterface | None):
        """
        Быстрые проверки до маршрутизации.
        :param request: Запрос
        :param evnetStorage: Контейнер событий
        :return: Подготовленный ответ или None
        """
        if request.type == 'lifespan' or request.type is None:
            return BaseResponse(status=200, body=None, request=request)

        cors_response = self._cors_preflight_response(request)
        if cors_response is not None:
            return self._to_protocol_response(cors_response, request=request)

        before_request = getattr(evnetStorage, "get", lambda _key: None)('before_request')
        if before_request:
            for handler in before_request:
                resp = handler(request)
                if resp:
                    if isinstance(resp, str):
                        return BaseResponse(status=200, body=resp, request=request)
                    return resp
        return None

    def _matching_path_instances(self, path: str):
        matched = []
        for instance in self._runtime_instances():
            route_node, _ = instance.match_with_params(path)
            if route_node is not None:
                matched.append(instance)
        return matched

    def _apply_cors_to_error_response(self, response, request):
        if request is None:
            return response

        for instance in self._matching_path_instances(request.path):
            for middleware in getattr(instance, "get_middlewares", lambda: [])():
                if getattr(middleware, "is_cors_middleware", False):
                    response = middleware.apply(response, request)
        return response

    def _runtime_instances(self):
        for _, instance in itinerary.instance_list():
            if instance.__class__.__module__.startswith("muscles.asgi"):
                yield instance

    def _cors_preflight_response(self, request):
        if (request.method or "").upper() != "OPTIONS":
            return None
        matching_instances = self._matching_path_instances(request.path)
        middleware_items = [
            middleware
            for instance in matching_instances
            for middleware in getattr(instance, "get_middlewares", lambda: [])()
            if getattr(middleware, "is_cors_middleware", False)
        ]
        if not middleware_items:
            middleware_items = [
                middleware
                for _, instance in itinerary.instance_list()
                for middleware in getattr(instance, "get_middlewares", lambda: [])()
                if getattr(middleware, "is_cors_middleware", False)
            ]
        for middleware in middleware_items:
            return middleware.preflight_response(request)
        return None

    def _resolve_route(self, request):
        """
        Разрешение маршрута по кэшу/реестру.
        :param request: Запрос
        :return: Параметры найденного маршрута.
        """
        route_key = (
            request.path,
            request.method.lower() if request.method else "",
            (request.content_type or "").lower(),
        )
        dictionary = {}
        cached_route = self._route_cache.get(route_key)
        if cached_route is not None:
            cached_instance, cached_call, dictionary = cached_route
            if cached_call:
                request.route = cached_call
                request.itinerary = cached_instance
            return dictionary
        if request.route is None:
            for instance in self._runtime_instances():
                call, dictionary = instance.get_current_route(request)
                if call:
                    request.route = call
                    request.itinerary = instance
                    self._route_cache[route_key] = (instance, call, dictionary)
                    break
            if request.route is None:
                self._route_cache[route_key] = (None, None, {})
        if request.route and 'instance' in request.route.keys():
            for func in request.route['instance'].get_event('before_request'):
                func(request)
        return dictionary

    async def _maybe_await(self, value):
        if inspect.isawaitable(value):
            return await value
        return value

    def _header_lookup(self, headers, name):
        return self._backend_pipeline.header_lookup(headers, name)

    def _coerce_value(self, annotation, value):
        return self._backend_pipeline.coerce_value(annotation, value)

    def _coerce_body(self, annotation, payload):
        return self._backend_pipeline.coerce_body(annotation, payload)

    def _resolve_dependency(self, annotation):
        return self._backend_pipeline.resolve_dependency(annotation)

    def _build_handler_kwargs(self, handler, request, dictionary):
        return self._backend_pipeline.build_handler_kwargs(handler, request, dictionary)

    async def _run_guards(self, request):
        return await self._backend_pipeline.run_guards_async(request)

    def _has_exception_mapping(self, error, request):
        current_itinerary = getattr(request, "itinerary", None)
        finder = getattr(current_itinerary, "_find_exception_error_mapping", None)
        if finder is None:
            return False
        status, handler = finder(error)
        return status is not None or handler is not None

    def _prepare_error(self, err, request=None):
        current_itinerary = getattr(request, "itinerary", None)
        if current_itinerary is None:
            return err, None
        call = current_itinerary.get_current_error_handler(err)
        if call and call.get("handler"):
            return err, call
        return err, None

    async def _run_security(self, request):
        return await self._backend_pipeline.run_security_async(request)

    async def _call_route_handler(self, request, dictionary):
        return await self._backend_pipeline.call_route_handler_async(
            request,
            dictionary,
            controller_factory=self.__get_controller_instance,
        )

    async def _call_handler(self, request, dictionary):
        """
        Вызов бизнес-обработчика маршрута.
        :param request: Запрос
        :param dictionary: Параметры маршрута
        :return: Результат обработчика
        """
        return await self._backend_pipeline.call_handler_async(
            request,
            dictionary,
            controller_factory=self.__get_controller_instance,
        )

    def _convert_response(self, response, request):
        """
        Нормализация ответа в протокольный формат.
        :param response: Результат бизнес-обработчика
        :param request: Запрос
        :return: BaseResponse
        """
        response = self._to_protocol_response(response, request=request)
        if hasattr(request.itinerary, 'modify_response'):
            response = request.itinerary.modify_response(response)
        return response

    async def handle_static(self, static, request):
        """
        Обработчик статических файлов
        :param static: Путь к диреткории с файлами
        :param request: Объект запроса
        :return:
        """
        path = request.path.replace(static['prefix'] + '/', '', 1)
        resp_file = os.path.join(static['directory'], unquote(path))

        if not os.path.isfile(resp_file):
            raise NotFoundException(status=404, reason='Not found')
        try:
            with io.open(resp_file, "rb") as f:
                body = f.read()

            resp = BaseResponse(status=200, file=resp_file, body=body, request=request)

            if static['handler'] is not None:
                resp = static['handler'](resp)

            return await self.__transport.make_response(resp)
        except Exception:
            raise NotFoundException(status=404, reason='Not found')

    async def send_error(self, err, request=None):
        """
        Отправляет ответ ошибки
        :param err: Объект ошибки или текст ошибки
        :param request: Объект запроса
        :return:
        """
        err, mapped_call = self._prepare_error(err, request=request)
        payload = normalize_problem_payload(err, request=request, include_trace=self.debug)
        status = payload.get("status", 500)
        title = payload.get("title")
        self.logger.error("ASGI error status=%s reason=%s", status, title)

        if self.debug:
            trace = payload.get("trace")
            self.logger.debug("%s", "\n".join(trace) if isinstance(trace, list) else trace)

        response: Response | BaseResponse
        if isinstance(self.__error_handler, type) and issubclass(self.__error_handler, Exception):
            error_handler = cast(Any, self.__error_handler)
            err_response = error_handler().handler(
                status=status,
                reason=title,
                body=payload,
                trace=payload.get("trace"),
                request=request,
            )
            if isinstance(err_response, BaseResponse):
                response = err_response
            elif isinstance(err_response, dict):
                response = Response(
                    status=status,
                    body=err_response,
                    headers=[("Content-Type", "application/problem+json")],
                    request=request,
                    content_type='application/problem+json',
                )
            else:
                response = Response(
                    status=status,
                    body=payload,
                    headers=[("Content-Type", "application/problem+json")],
                    request=request,
                    content_type='application/problem+json',
                )
        else:
            response = Response(
                status=status,
                body=payload,
                headers=[("Content-Type", "application/problem+json")],
                request=request,
                content_type='application/problem+json',
            )
        # traceback.print_exc(file=sys.stdout)
        # call = routes.get_current_error_handler(resp)

        if mapped_call:
            result = await self._maybe_await(
                mapped_call['handler'](request, response)
            )

            if isinstance(result, BaseResponse):
                response = result
            else:
                response = self._to_protocol_response(
                    result,
                    request=request,
                    status=status
                )

        else:
            default_call = None

            for instance in self._runtime_instances():
                call = instance.get_current_error_handler(response)

                if not call:
                    continue

                # Сначала ищем handler конкретного HTTP-кода.
                if call.get("code") == status:
                    result = await self._maybe_await(
                        call["handler"](request, response)
                    )

                    if isinstance(result, BaseResponse):
                        response = result
                    else:
                        response = self._to_protocol_response(
                            result,
                            request=request,
                            status=status,
                        )
                    break

                # Default сохраняем, но не используем пока
                # не убедились, что конкретного handler нет.
                if call.get("code") is None and default_call is None:
                    default_call = call

            else:
                # Ни один конкретный handler не найден.
                if default_call:
                    result = await self._maybe_await(
                        default_call["handler"](request, response)
                    )

                    if isinstance(result, BaseResponse):
                        response = result
                    else:
                        response = self._to_protocol_response(
                            result,
                            request=request,
                            status=status,
                        )

        response = self._apply_cors_to_error_response(response, request)
        return await self.__transport.make_response(response)
