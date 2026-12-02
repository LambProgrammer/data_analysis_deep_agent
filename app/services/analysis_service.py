import asyncio
import logging
import uuid
from pathlib import Path

from procrastinate import JobContext, RetryStrategy

from app.core.dependencies import task_sandbox_agent
from app.core.queue import app as procrastinate_app
from app.utils.db import update_task_db

logger = logging.getLogger(__name__)

# 图表保存的固定位置（必须在 ./data/ 下）
DATA_DIR = Path(__file__).resolve().parent.parent.parent / "data"

# 上传文件到沙箱的超时（秒）。见 dependencies.SANDBOX_CREATE_TIMEOUT_S 的说明：
# Modal 连接异常时底层会重试数分钟才报错，客户侧表现为"点了没反应"。
UPLOAD_TIMEOUT_S = 120

# 任务最多尝试次数（含首次）。必须与 RetryStrategy.max_attempts 保持一致：
# 只有到达最后一次才把任务写成 failed，否则会把"还会重试"误报成"失败"。
MAX_ATTEMPTS = 3


def _dump_agent_commands(messages, task_id: str) -> None:
    """
    尽力把 agent 执行过的命令落盘，便于复盘（例如"为什么这次图是方块"）。

    这是诊断辅助，不是业务逻辑：失败只告警，绝不影响任务结果。
    """
    try:
        commands = []
        for message in messages:
            for tool_call in getattr(message, "tool_calls", None) or []:
                args = tool_call.get("args") or {}
                command = args.get("command") or args.get("cmd")
                if command:
                    commands.append(command if isinstance(command, str) else str(command))
        if not commands:
            return
        dump_path = DATA_DIR / f"{task_id}_code.txt"
        dump_path.write_text(
            "\n\n# ---- 下一次执行 ----\n\n".join(commands),
            encoding="utf-8",
        )
        logger.info("[产物] 已保存 agent 执行命令 -> %s", dump_path.name)
    except Exception as exc:
        logger.warning("保存 agent 执行命令失败（不影响任务）: %s", exc)


def build_analysis_prompt(remote_filename: str, task_id: str) -> str:
    """
    构建发给 agent 的分析指令。

    抽成独立函数的原因：
      1. 可以离线打印、审查、对比（不需要真的跑一次 Modal 沙箱）
      2. 报告结构（骨架）集中在一处维护，改模板不用在长字符串里翻

    报告骨架来自《分析报告骨架 L1》：五节固定，永不增删章节。
    变的是内容（场景契约 / 客户定制），不是结构。
    """
    return (
        f"分析文件 {remote_filename}，完成探索性数据分析并给出至少3个关键发现。\n"
        "如果是 Excel 文件，用 pandas.read_excel() 读取。\n\n"

        "## 核心规则（覆盖默认行为，必须严格遵守）\n"
        "1. **直接分析，禁止提前读文件**：用 pandas 直接读取文件，绝对不要先用 read_file 查看内容。\n"
        "2. **分两步执行，不要合并成一步**：\n"
        "   · 第 1 步：数据读取 + 分析计算 + 图表绘制，用一次 python -c 完成。\n"
        "   · 第 2 步：**单独**写报告文件，必须用 heredoc，格式：\n"
        f"     cat > {task_id}_analysis.txt <<'EOF'\n"
        "     （报告正文，按下面的五节结构）\n"
        "     EOF\n"
        "   · **严禁**在 python -c 里用三引号写长文本：嵌套引号会因 shell 转义失败，"
        "报 SyntaxError: unterminated triple-quoted string literal，报告就写不出来了。\n"
        "3. **写完后只做一次存在性确认**：`ls -l` 看一眼报告文件在不在即可；"
        "不要通读内容，也不要重跑分析。\n"
        "4. **只允许执行三条命令，禁止任何探索性命令**：\n"
        "   ① 分析 + 画图（一条 python -c；把 shape/head/describe 这些探索放进这一条里顺便打印）\n"
        "   ② 写报告（一条 heredoc）\n"
        "   ③ `ls -l` 确认报告存在\n"
        "   **严禁**为了「先看看数据长什么样」单独跑一条命令——实测这会把执行步数耗尽，"
        "直接导致报告写不出来（已有真实故障）。\n\n"

        "## 问题解决策略（避免陷入死循环）\n"
        "- 如果第一次执行代码后出现错误，不要尝试小修小补（如修改单个变量、调整参数）。\n"
        "- 你应该**根据错误信息，重新设计一段全新的完整代码**，确保逻辑清晰、一步到位，然后立即执行。\n"
        "- 如果连续两次执行都失败，**立刻停止执行代码**，用中文总结当前已发现的问题和已完成的分析，不要继续尝试。\n\n"

        "## 字体规则（违反会导致整张图表报废）\n"
        "- 环境已预配置好中文字体，**禁止**修改任何 matplotlib 字体设置：\n"
        "  不要写 rcParams['font.sans-serif']、rcParams['font.family']、\n"
        "  fontproperties、fontfamily。\n"
        "- 直接使用默认字体即可，中文会自动正常显示。\n\n"

        "## 报告结构（必须严格照此结构，五节标题原样照抄，不得增删章节）\n"
        f"分析报告写入 {task_id}_analysis.txt，内容按下面五节组织：\n"
        "一、数据概览\n"
        "  · 规模：行数、字段数、时间范围（能识别才算）\n"
        "  · 完整度：缺失最严重的 3 个字段及缺失率\n"
        "  · 能回答什么、不能回答什么（各 1-2 句，明确边界）\n"
        "二、关键发现\n"
        "  · 3-5 条，每条写成：一句话结论 + 具体数字 + 对比 + 依据\n"
        "  · 必须有数值，禁止「较大」「明显」「较多」这类无数字表述\n"
        "三、异常预警\n"
        "  · 逐条列：异常位置 / 可能原因 / 建议核实方向\n"
        "  · 没有异常就写「本次数据未发现显著异常」，不得留空\n"
        "四、建议\n"
        "  · 2-3 条，每条必须能落地成具体动作，禁止「加强管理」这类空话\n"
        "五、附录：图表\n"
        "  · 图 1 / 图 2 …… 每张图配一句话说明它说明了什么\n\n"

        "## 报告禁令（违反即视为不合格）\n"
        "- 禁止预测：不写「预计增长 X%」「大概率会」，只描述已发生的数据\n"
        "- 禁止承诺：不写「可以提升」「能够优化」这类效果承诺\n"
        "- 禁止编造：每个数字都必须来自实际计算结果，算不出来就不写\n\n"

        "## 输出要求\n"
        f"- 图表保存为 {task_id}_chart.png，dpi=150，标题/轴标签/图例必须使用中文。\n"
        f"- 分析报告保存为 {task_id}_analysis.txt，使用中文，按上面五节结构撰写。\n\n"

        "## 路径约定\n"
        "工作目录为 /data，保存文件时直接写文件名，不加路径前缀。\n\n"

        "## 环境\n"
        "python3、pandas、matplotlib、openpyxl 已预装，直接 import 使用。"
    )


def ensure_report_file(report_path: Path, final_answer: str) -> bool:
    """
    保证报告文件存在：agent 没写出来时，用它的最终回答兜底生成一份。

    为什么需要兜底：
      交付链路里「有一份能下载的报告」比「结构完美但文件不存在」重要得多。
      实测中 agent 用 python -c 拼长文本时会踩 shell 转义，
      报 SyntaxError: unterminated triple-quoted string literal，报告直接丢失。

    返回：是否走了兜底（True = 原本缺失，已补写）。
    """
    if report_path.exists():
        return False

    logger.warning("[兜底] 报告文件缺失，改用 agent 最终回答生成：%s", report_path.name)
    report_path.write_text(
        "（说明：本报告由 agent 的最终回答自动生成。"
        "原始报告文件写入失败，常见原因是长文本在 shell 中被转义破坏。）\n\n"
        + final_answer,
        encoding="utf-8",
    )
    logger.info("[兜底] 已生成报告 -> %s", report_path.name)
    return True


@procrastinate_app.task(
    name="run_analysis",
    pass_context=True,  # 需要 context.job.attempts 判断是不是最后一次尝试
    # 偶发的 TLS 握手失败 / 网络瞬断，不应让客户直接看到"失败"。
    # 3 次尝试 + 指数退避：每次重试都会重新协商连接，可绕开坏节点。
    retry=RetryStrategy(max_attempts=MAX_ATTEMPTS, exponential_wait=10),
)
async def run_analysis_task(context: JobContext, file_path: str, task_id: str):
    """
    由 Procrastinate Worker 调用的任务函数。
    成功时返回结果字典，失败时自动记录异常。
    """

    # 校验 file_path 在允许的目录内
    uploads_dir = DATA_DIR / "uploads"
    resolved_path = Path(file_path).resolve()
    if not str(resolved_path).startswith(str(uploads_dir.resolve())):
        raise ValueError(f"非法的文件路径: {file_path}")

    logger.info("[1/5] 任务开始 task_id=%s file=%s", task_id, Path(file_path).name)

    # 更新状态为 running
    await update_task_db(task_id=task_id, status='running')

    try:
        logger.info("[2/5] 创建 Modal 沙箱 ...")
        async with task_sandbox_agent() as (sandbox, agent):
            logger.info("[3/5] 沙箱就绪，上传文件 ...")
            # ========== 上传文件到沙箱 ==========
            remote_filename = f"/data/{task_id}_{Path(file_path).name}"
            try:
                await asyncio.wait_for(
                    sandbox.filesystem.copy_from_local.aio(file_path, remote_filename),
                    timeout=UPLOAD_TIMEOUT_S,
                )
            except TimeoutError as exc:
                raise RuntimeError(
                    f"上传文件到沙箱超时（>{UPLOAD_TIMEOUT_S}s），可能是 Modal 连接异常"
                ) from exc
            logger.info("[4/5] 文件已上传，开始 agent 分析 ...")

            # 分析指令（五节报告骨架维护在 build_analysis_prompt 里）
            input_message = {
                "role": "user",
                "content": build_analysis_prompt(remote_filename, task_id),
            }


            # ========== 带有步数限制和兜底总结的 Agent 执行 ==========
            messages = [input_message]
            thread_id = str(uuid.uuid4())

            config = {
                "configurable": {"thread_id": thread_id},
                # 24 步：够 分析+画图 → 失败重试一次 → 写报告 → ls 确认。
                # 原来是 10，改成分两步写报告后不够用（实测在第 2 步前就耗尽）。
                "recursion_limit": 24
            }

            try:
                result = await agent.ainvoke(
                    {"messages": messages},                             # type: ignore
                    config=config                                       # type: ignore
                )
                messages = result["messages"]
            except Exception as e:
                # 如果是因为递归限制触发的错误，注入强制总结消息再试一次
                if "Recursion limit" in str(e) or "GRAPH_RECURSION_LIMIT" in str(e):
                    stop_message = {
                        "role": "user",
                        "content": (
                            "已达到最大执行步数。请立刻停止编写和运行代码。"
                            "根据当前已有的分析结果，用中文输出最终总结，内容应包括："
                            "1) 已发现的数据关键发现（至少3条，如果数据不足就基于已运行的部分说明）"
                            "2) 已生成的文件列表（图表、报告等）"
                            "3) 如果图表或报告未成功生成，请说明原因"
                        )
                    }
                    messages.append(stop_message)
                    # 再次调用，这次设更小的 recursion_limit 确保快速结束
                    try:
                        result = await agent.ainvoke(
                            {"messages": messages},                             # type: ignore
                            config={
                                "configurable": {"thread_id": thread_id},
                                "recursion_limit": 4
                            }
                        )
                        messages = result["messages"]
                    except Exception:
                        # 如果还是失败，就用最后一次的消息内容作为总结
                        pass
                else:
                    raise  # 其他异常直接抛给外层处理

            # 无论正常结束还是兜底，最后一条消息即为最终回答
            final_answer = messages[-1].content                                 # type: ignore

            # 尽力把 agent 执行过的命令落盘，便于复盘（失败不影响任务）
            _dump_agent_commands(messages, task_id)

            logger.info("[5/5] agent 分析结束，回收产物 ...")

            # --- 下载产物到本地 ---
            local_chart = DATA_DIR / f"{task_id}_chart.png"
            local_report = DATA_DIR / f"{task_id}_analysis.txt"
            chart_available = False

            # 图表下载
            chart_remote = f"/data/{task_id}_chart.png"
            try:
                await sandbox.filesystem.copy_to_local.aio(chart_remote, str(local_chart))
                chart_available = True
            except Exception as e:
                final_answer += f"\n\n（注意：图表下载失败 ({type(e).__name__}: {e})）"

            # 报告下载
            report_remote = f"/data/{task_id}_analysis.txt"
            try:
                await sandbox.filesystem.copy_to_local.aio(report_remote, str(local_report))
            except Exception as e:
                final_answer += f"\n\n（注意：报告下载失败 ({type(e).__name__}: {e})）"

            # 兜底：agent 没写出报告文件时（常见于长文本被 shell 转义搞坏），
            # 用它自己的最终回答生成一份报告，避免"有图无报告"的交付缺口。
            ensure_report_file(local_report, final_answer)

            # 更新数据库 tasks 表
            await update_task_db(
                task_id=task_id,
                status='completed',
                summary=final_answer,
                chart_path=str(local_chart) if chart_available else None,
                chart_available=chart_available,
            )

    except Exception as e:
        attempt = context.job.attempts
        if attempt >= MAX_ATTEMPTS:
            # 最后一次尝试：确实失败，前端应当停止轮询并提示用户
            logger.error("任务最终失败（第 %s/%s 次尝试）：%s", attempt, MAX_ATTEMPTS, e)
            await update_task_db(task_id=task_id, status='failed', error=str(e))
        else:
            # 后面还会自动重试，**不能**写成 failed：
            # 前端一看到 failed 就停止轮询，用户会一直看到过期的"失败"画面，
            # 即使重试早已成功、产物也已生成。
            logger.warning(
                "第 %s/%s 次尝试失败，稍后自动重试：%s", attempt, MAX_ATTEMPTS, e
            )
            # 保持 running（下一次尝试开头会再写一次 running 并清空 error）
        raise
