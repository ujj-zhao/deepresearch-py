"""服务化能力层：图运行时、SSE 事件翻译、请求模型。

与 api/ 的分工：api/ 只管 HTTP 协议（路由/校验/响应格式），
本包承载业务逻辑，不 import 任何 FastAPI 组件（schemas 除外，Pydantic 与框架无关）。
"""
