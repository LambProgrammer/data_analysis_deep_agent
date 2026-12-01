"""
FastAPI 依赖注入模块。

本模块使用 FastAPI 的依赖注入系统，集中管理应用核心组件的创建和缓存。
所有依赖工厂函数均使用 @lru_cache() 装饰，确保返回的实例在应用生命周期内
只创建一次，避免重复初始化重量级资源（如 LocalShellBackend、Agent）。
"""

import asyncio  # 用于给沙箱创建加超时（避免 TLS 握手失败时长时间挂起）
from contextlib import asynccontextmanager  # 用于创建异步上下文管理器
from functools import lru_cache  # 缓存函数调用结果，实现单例模式
from pathlib import Path

import modal
from deepagents import create_deep_agent  # 工厂函数：创建具备工具调用能力的 Agent
from langchain_modal import ModalSandbox
from langgraph.checkpoint.memory import (
    InMemorySaver,  # LangGraph 的内存检查点存储器（用于多轮对话状态持久化）
)

from app.core.modal_app import APP_NAME
from llm_provider import get_deepseek_llm  # 外部定义的 DeepSeek LLM 实例

# 计算项目根目录的绝对路径
# __file__ 是当前文件的路径，例如 /project/app/core/dependencies.py
# .resolve() 获得绝对路径
# .parent 获取父目录（第一次得到 core/，第二次得到 app/，第三次得到项目根目录）
# 因此 _root 指向项目根目录（与 main.py 同级的目录）
_root = Path(__file__).resolve().parent.parent.parent  # 项目根目录

# skills 目录的绝对路径
SKILLS_DIR = _root / "skills"

# 创建沙箱的超时（秒）。正常 10–40 秒即可创建完成；
# 超过这个时间基本可判定为 Modal 侧连接异常，快速失败比一直等更有价值。
SANDBOX_CREATE_TIMEOUT_S = 180



@lru_cache
def get_checkpointer():
    """
    创建并缓存 Agent 的内存检查点存储器。

    LangGraph 使用检查点（Checkpoint）来保存对话状态和已执行的操作步骤。
    InMemorySaver 将状态保存在内存中，适用于单个服务实例的场景。

    注意：
    - 服务重启后内存状态会丢失，生产环境可替换为持久化存储器（如 SqliteSaver）。
    - 如果不需要多轮对话状态管理，也可以不注入 Checkpointer。

    返回：
        InMemorySaver 实例，该实例会被缓存，多个 Agent 调用共享同一存储。
    """
    return InMemorySaver()



# ========== 任务级沙箱后端 ==========
@asynccontextmanager
async def task_sandbox_agent():
    """
    为单个分析任务创建一个独立的 Modal 沙箱和 Agent。

    使用异步上下文管理器 (async with) 自动管理沙箱的创建和销毁，
    确保任务执行完毕后立即释放资源，并完全隔离不同任务的执行环境。

    Yields:
        Agent 实例，可直接用于 agent.ainvoke() 等操作。

    用法示例:
        async with task_sandbox_agent() as agent:
            result = await agent.ainvoke(...)
    """

    # 1. 构建预装分析依赖 + 中文字体的镜像
    #
    # 为什么装字体（而不是在生成的代码里写 plt.rcParams）：
    #   - 生成的代码由 LLM 写，会忘、会写错、会被降级路径截断
    #   - 镜像层配置是确定性的，生成代码"什么都不用做"就能显示中文
    #
    # 三个关键点：
    #   ① apt_install 字体包，让 font_manager 能扫描到
    #   ② MPLCONFIGDIR + matplotlibrc 让 matplotlib 默认就用它
    #   ③ 构建期 assert：字体没注册上就让构建失败，而不是运行时才发现方块
    #
    # 为什么 add_local_file 要 copy=True：
    #   Modal 规定 add_local_* 之后不能再跑构建步骤（run_commands），
    #   否则抛 InvalidError。copy=True 会把文件直接烘进镜像，后续 run_commands 才合法。
    #   代价是本地文件改动会触发重建 —— 但 matplotlibrc 本来就该随镜像一起版本化。
    image = (
        modal.Image.debian_slim()
        .apt_install("fonts-wqy-zenhei")
        .pip_install("pandas", "matplotlib", "openpyxl")
        .env({"MPLCONFIGDIR": "/root/.mplconfig"})
        .add_local_file(
            "app/assets/matplotlibrc",
            "/root/.mplconfig/matplotlibrc",
            copy=True,
        )
        .run_commands(
            # 单条断言同时验证两件事：① 字体真的装上了（在 fontManager 里）
            # ② matplotlibrc 真的被读到（rcParams 生效）。任一不满足 → 构建失败，
            # 不会带着"方块图"上线。
            "MPLCONFIGDIR=/root/.mplconfig python -c "
            "\"import matplotlib, matplotlib.font_manager as fm; "
            "fonts = [f.name for f in fm.fontManager.ttflist]; "
            "rc = matplotlib.rcParams['font.sans-serif']; "
            "assert any('WenQuanYi' in n for n in fonts), ('font not installed', fonts[:5]); "
            "assert any('WenQuanYi' in x for x in rc), ('rc not applied', rc); "
            "print('[image-check] installed =', [n for n in fonts if 'WenQuanYi' in n]); "
            "print('[image-check] rc =', rc)\""
        )
    )

    # 2. 查找已部署的 Modal App（确保已执行 modal deploy app/core/modal_app.py）
    app = await modal.App.lookup.aio(APP_NAME)

    # 3. 创建沙箱
    #
    # 为什么要包一层 wait_for：
    #   Modal 的 command router 偶发 TLS 握手失败（unable to get issuer certificate）时，
    #   底层 gRPC 会一直重试，实测要 5 分钟才抛错。客户侧只看到"点了没反应"。
    #   这里显式限时，把"卡死"变成"快速失败"，交给任务级 retry 重新协商。
    sandbox = await asyncio.wait_for(
        modal.Sandbox.create.aio(
            app=app,
            image=image,
            timeout=600,      # 单个任务最长执行时间（秒）
            workdir="/data",
        ),
        timeout=SANDBOX_CREATE_TIMEOUT_S,
    )


    backend = ModalSandbox(sandbox=sandbox)
    checkpointer = get_checkpointer()


    # 4. 创建 Agent
    agent = create_deep_agent(
        model=get_deepseek_llm(),
        backend=backend,
        checkpointer=checkpointer
    )

    try:
        yield sandbox, agent          # 将 Agent和sandbox 交给任务函数

    # 5. 无论任务成功还是失败，都确保销毁沙箱
    finally:
        await sandbox.terminate.aio()
