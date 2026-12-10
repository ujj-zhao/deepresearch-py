"""图运行时：进程级单例管理（对照 Java 版 CompiledGraph 的 @Bean 单例）。

必须单例的三个理由：
- 编译图有成本，每请求重建纯属浪费；
- SqliteSaver 连接由图持有，多实例 = 多条 sqlite 连接；
- interrupt/resume 依赖"同一图定义 + 同一 thread_id"读写检查点。

时序：main.py 的 lifespan 启动时 init_graph()；路由层只 get_graph()。
build_graph 延迟导入：API 层 import 不牵动图依赖链（与 cli.py 同款约定）。
"""

_graph = None


def init_graph(checkpointer) -> None:
    """启动时编译并持有图（只在 lifespan 调一次，不做幂等）。"""
    global _graph
    from deepresearch.graph.build import build_graph

    _graph = build_graph(checkpointer)


def get_graph():
    """取编译好的图；未初始化直接报错（属启动时序 bug，不是请求问题）。"""
    if _graph is None:
        raise RuntimeError("图未初始化：检查 lifespan 是否先执行了 init_graph")
    return _graph
