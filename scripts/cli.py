"""命令行入口：七个命令（六个阶段 + `run` 编排）+ 一个维护命令 `dedup`。

**阶段命令面就是这七个，不得新增**：`scan` / `check` / `translate` / `validate` /
`write` / `verify` / `run`。`check` / `translate` / `validate` / `write` /
`verify` 允许一个**可选位置参数** `<图名_hash>`（多图显式指定），
该位置参数不是开关、不扩命令面。

`dedup` 是**维护命令**，不属六个阶段：它只对已有 `entries.json` 重打
`dedup_role` / `dedup_of` / `dedup_key` 三个字段（先 `clear` 再 `mark`），不写 `stats`
段、不进 `run` 编排、不改状态。`scan` 末尾已自动打标，只有在「旧产物」「改了
`prompt_version` / `model`」或「怀疑标错」时才需要它。

`write` / `verify` 不传输入路径：输入路径记录在 `manifest.root`，产物目录
由 `--work` 或可选位置参数 `<图名_hash>` 按产物目录结构自识别。

退出码（`--help` 与 `SKILL.md` 同口径）：
`0` 成功、`1` 阶段判据不通过、`2` 用法 / 配置错误。
"""

from __future__ import annotations

import argparse
import json
import pathlib
import sys
from typing import List, Sequence

import apply
import agentplan
import check as check_mod
import config as config_mod
import dedup as dedup_mod
import entries as entries_mod
import glossary
import registry
import report
import scan
import translate as translate_mod
import validate as validate_mod

EXIT_OK = 0
EXIT_GATE_FAILED = 1
EXIT_USAGE = 2

#: 六个阶段名（实现状态一律登记为阶段名）。
STAGES = ("scan", "check", "translate", "validate", "write", "verify")
#: `run` 为六阶段编排；`dedup` 是维护命令，**不是第七阶段** —— 它不写 `stats` 段、
#: 不进 `run` 编排，只给已有产物补打 primary / alias 标记。
COMMANDS = STAGES + ("run", "dedup")

DEFAULT_WORK = "./.mc-l10n"

#: skill 根（`cli.py` 所在目录的上一级）。产物落进来就会跟着 skill 一起被分发 / 提交。
SKILL_ROOT = pathlib.Path(__file__).resolve().parent.parent

_STAGE_HELP = {
    "scan": "只读盘点：建 entries.json / manifest.json / census 与专名候选表",
    "check": "翻译前覆盖闸门：unsupported 清单、census、registry 自检、按组重建器往返",
    "translate": "调 API 批量回填 translation（gate != pass 直接拒绝）",
    "validate": "逐条执行 validate.check，产出 rejects.json",
    "write": "事务写回（单文件原子）；--dry-run 执行到 apply_one 为止、不落盘",
    "verify": "验收 + 清单导出，产出 report.md",
    "run": "串六阶段，任一阶段不过即停止并给出固定修复命令",
    "dedup": "维护命令：给已有产物重打去重标记（不改状态、不写 stats）",
}

_EPILOG = """\
退出码：
  0  成功
  1  阶段判据不通过
  2  用法 / 配置错误

产物根：--work（默认 ./.mc-l10n），可指向产物根或单图目录两种形态。
多图显式指定：check/translate/validate/write/verify 均接受一个可选位置参数
<图名_hash>，或把 --work 直接指向单图目录；存在多个图目录时不传会报错并列候选。
"""


def _common_parent() -> argparse.ArgumentParser:
    """通用开关：`--work` / `--mcver` / `--export-unsupported`（辅助开关）。"""
    parent = argparse.ArgumentParser(add_help=False)
    parent.add_argument(
        "--work",
        default=DEFAULT_WORK,
        metavar="DIR",
        help=f"产物根目录，默认 {DEFAULT_WORK}",
    )
    parent.add_argument(
        "--mcver",
        default=None,
        metavar="VER",
        help="版本串无法判定时人工指定（如 1.21.11 / 26.3），不得写默认格式",
    )
    parent.add_argument(
        "--export-unsupported",
        action="store_true",
        help="导出 unsupported 清单，作为补 registry 的输入",
    )
    return parent


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mc-l10n",
        description="把 Minecraft 存档 / 数据包 / 资源包 / 光影包中的玩家可见英文就地换成中文。",
        epilog=_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    common = _common_parent()
    subparsers = parser.add_subparsers(
        dest="command",
        title="命令",
        metavar="<命令>",
        required=True,
    )

    scan = subparsers.add_parser("scan", parents=[common], help=_STAGE_HELP["scan"])
    scan.add_argument("path", help="待扫描路径（world / datapack / resourcepack / shaderpack）")
    scan.add_argument(
        "--discard-old",
        action="store_true",
        help="丢弃上一轮条目表（读不出、或明确不要旧译文时用，旧译文一并删除）",
    )

    run = subparsers.add_parser("run", parents=[common], help=_STAGE_HELP["run"])
    run.add_argument("path", help="待处理路径")
    run.add_argument(
        "--discard-old",
        action="store_true",
        help="丢弃上一轮条目表（同 scan；旧译文一并删除）",
    )
    run.add_argument(
        "--only",
        action="append",
        default=None,
        metavar="UID",
        help=(
            "重放指定条目（可重复）；仅 run 接受，自动扩展到同 group_id 全部条目。"
            "已写回的条目也可重放（written / written_noop）：起始阶段 translate，"
            "定位靠写回时记下的锚点 written_value，不重扫"
        ),
    )

    for name in ("check", "translate", "validate", "write", "verify"):
        stage = subparsers.add_parser(name, parents=[common], help=_STAGE_HELP[name])
        stage.add_argument(
            "map_dir",
            nargs="?",
            default=None,
            metavar="图名_hash",
            help="可选位置参数：多图时显式指定单图目录；单图可省略",
        )
        if name == "write":
            stage.add_argument(
                "--dry-run",
                action="store_true",
                help="执行到 apply_one 为止，一个字节不落盘",
            )
            stage.add_argument(
                "--allow-pending",
                action="store_true",
                help=(
                    "内存里还有未到终态的条目（todo / translate_failed / rejected / "
                    "idle_pending / ref_mismatch / syntax_bad / capacity_rejected）时"
                    "仍然写回。写回后闸门 4 需要重扫才能复核，这些条目将无法补翻"
                ),
            )
        if name == "translate":
            stage.add_argument(
                "--retry-failed",
                action="store_true",
                help=(
                    "先把上一轮 translate_failed 的条目整组退回 todo 再重翻"
                    "（与 --only 互斥；--only 只挂 run）"
                ),
            )
            stage.add_argument(
                "--backend",
                choices=("api", "agent"),
                default="agent",
                help=(
                    "默认 agent：读写本地清单，不调 API、不要密钥；"
                    "api = 联网提速（需要密钥，体量超预算时才用）。"
                    "api 的**第一跑只出估算**（退出码 2、不发请求），看过数字再跑一次才执行"
                ),
            )
        if name == "validate":
            stage.add_argument(
                "--retry-rejected",
                action="store_true",
                help=(
                    "把 rejected / capacity_rejected 退回 todo（只做重置，"
                    "随后请重跑 translate，再跑 validate）"
                ),
            )

    # `dedup`：维护命令，参数面与只读阶段一致（可选 `<图名_hash>` + `--work`）。
    dedup_cmd = subparsers.add_parser("dedup", parents=[common], help=_STAGE_HELP["dedup"])
    dedup_cmd.add_argument(
        "map_dir",
        nargs="?",
        default=None,
        metavar="图名_hash",
        help="可选位置参数：多图时显式指定单图目录；单图可省略",
    )

    return parser


class CliError(Exception):
    pass


def _work_inside_skill(work: str) -> pathlib.Path | None:
    """`--work` 解析后落进 skill 根 ⇒ 返回该路径，否则 `None`。

    默认值是 CWD 相对的 `./.mc-l10n`，而入口 `cli.py` 就在 `scripts/` 里：在 skill
    目录里直接敲命令，产物正好落进 skill 本体。判据只管「是不是落在 skill 根里」，
    不猜用户想用哪个目录。
    """
    try:
        target = pathlib.Path(work).expanduser().resolve()
    except (OSError, RuntimeError):  # 路径非法 / 盘符不存在 —— 交给后续阶段自己报
        return None
    if target == SKILL_ROOT or SKILL_ROOT in target.parents:
        return target
    return None


def _work_guard(args: argparse.Namespace) -> str | None:
    """产物根落在 skill 根内时的拦截文案（含一条能直接粘的正确命令）。"""
    target = _work_inside_skill(str(args.work))
    if target is None:
        return None
    given = getattr(args, "path", None)
    # 建议落点跟着输入路径走（存档 / 包旁边）；`check` / `write` 这类命令没有输入路径，
    # 退回当前目录（用户正站在自己的工区里），当前目录也在 skill 里时再退回 skill 的
    # 上一级 —— 三种情形都保证不在 skill 根内。
    if isinstance(given, str) and given:
        base = pathlib.Path(given).expanduser().resolve().parent
    else:
        cwd = pathlib.Path.cwd().resolve()
        base = SKILL_ROOT.parent if _work_inside_skill(str(cwd)) else cwd
    suggestion: List[str] = [str(args.command)]
    if isinstance(given, str) and given:
        suggestion.append(given)  # scan / run 的输入路径是必填位置参数，不能丢
    suggestion.extend(["--work", str(base / ".mc-l10n")])
    return (
        f"--work 落在 skill 目录内（{target}）：产物不得写进随包分发的 skill 本体。\n"
        "改法：把 --work 指到工作区（存档 / 包所在目录，或任意不属于 skill 的目录），例如\n"
        f"  {config_mod.self_command(*suggestion)}"
    )


def _is_map_dir(path: pathlib.Path) -> bool:
    """单图目录判据（自识别）：同时含 `entries.json` 与 `manifest.json`。"""
    return (path / "entries.json").is_file() and (path / "manifest.json").is_file()


#: 正在执行的子命令名（`main()` 分发前写入）。只用于拼「下一步可粘贴的命令」。
#: 不从 `sys.argv` 读：`main(argv)` 被程序化调用时（测试、脚本封装）`sys.argv[1]`
#: 是宿主进程的第一个参数，拼出来的命令会指错子命令 —— 那比不给命令更坏。
_CURRENT_COMMAND = "check"


def _current_command() -> str:
    """当前子命令名 —— 只用于拼「下一步可粘贴的命令」。"""
    return _CURRENT_COMMAND


def _resolve_map_dir(work: str, explicit: str | None) -> pathlib.Path:
    """按产物目录结构解析出唯一单图目录：显式位置参数 > `--work` 自身 > 产物根下唯一子目录。"""
    base = pathlib.Path(work)
    if explicit is not None:
        named = pathlib.Path(explicit)
        for candidate in (named, base / explicit):
            if _is_map_dir(candidate):
                return candidate
        raise CliError(f"找不到单图目录: {explicit}（需含 entries.json 与 manifest.json）")
    if _is_map_dir(base):
        return base  # `--work` 直接指向单图目录
    subs = sorted(
        item for item in (base.iterdir() if base.is_dir() else []) if item.is_dir() and _is_map_dir(item)
    )
    if not subs:
        raise CliError(f"产物根 {work} 下没有 <图名_hash> 目录，请先跑 scan")
    if len(subs) > 1:
        names = " / ".join(item.name for item in subs)
        # 交接文案：列出候选之外再给一条**能直接粘**的命令 —— 只报名字等于让人
        # 回去自己拼路径（多图目录名里还带 hash，手抄必错）。图名是**位置参数**，
        # 不是开关：曾经写成 `--map`，那是 0.5 版删掉的旧参数，照着粘只会再报一次
        # 「unrecognized arguments」。
        raise CliError(
            f"存在多个图目录，请显式指定其一：{names}。下一步："
            f'{config_mod.self_command(_current_command(), subs[0].name, "--work", work)}'
            f"（把命令里的图名换成要处理的那一个）"
        )
    return subs[0]


def _root_of(map_dir: pathlib.Path) -> str:
    """从 `manifest.root` 取回输入路径（`manifest.root` 只记录调用方传入值）。"""
    manifest = map_dir / "manifest.json"
    try:
        payload = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise CliError(f"manifest.json 无法读取: {exc}") from exc
    root = payload.get("root")
    if not isinstance(root, str) or not root:
        raise CliError("manifest.root 缺失：请重跑 scan")
    return root


def _stage_work(args: argparse.Namespace) -> tuple:
    """`(输入路径, 产物根)`：`--work` 指向单图目录时取其父目录。"""
    map_dir = _resolve_map_dir(args.work, getattr(args, "map_dir", None))
    parent = map_dir.parent
    return _root_of(map_dir), str(parent if str(parent) else ".")


def _run_scan(args: argparse.Namespace) -> int:
    """`scan` 的真实实现：调 `scan.run`，打印一行摘要。"""
    try:
        work = str(args.work)
        base = pathlib.Path(work)
        notes: List[str] = []
        #: `--work` 可以指向单图目录。另外五个阶段由 `_stage_work()` 解析，只有
        # `scan` 是**建目录**的那一步 —— 必须在 `out_dir_for()` 拼层之前归一，否则
        # `<图名>_<hash>` 会被再套一层（`--work .mc-l10n/<图>_<hash>` ⇒
        # `.mc-l10n/<图>_<hash>/<图>_<hash>`），与 SKILL.md 的写法不符。
        # 判据含「只剩 manifest.json 的半成品目录」：首轮 scan 中途失败后重跑，
        # 若不归一就会又落进一个新子目录，两个半成品并排躺着。
        if _is_map_dir(base) or (base / "manifest.json").is_file():
            work = str(base.parent if str(base.parent) else ".")
            notes.append(f"`--work` 指向单图目录，产物根按上跳一级取父目录：{work}")
        result = scan.run(
            args.path, work=work, mcver=args.mcver, discard_old=bool(args.discard_old)
        )
    except scan.ScanError as exc:
        print(f"scan 失败: {exc}", file=sys.stderr)
        return EXIT_USAGE
    counts = result["counts"]
    for message in notes + list(result["messages"]):
        print(f"提示: {message}")
    print(
        f"scan 完成：条目 {counts['entries']} / {_todo_summary(counts)}"
        f" / unsupported {counts['unsupported']} / scan_failed {counts['scan_failed']}"
        f" → {result['out_dir']}"
    )
    if not result["ok"]:
        return EXIT_GATE_FAILED
    return EXIT_OK


def _run_write(args: argparse.Namespace) -> int:
    """`write` 的真实实现（含 `--dry-run`）。"""
    try:
        root, work = _stage_work(args)
        result = apply.run(
            root, work=work, dry_run=bool(args.dry_run), allow_pending=bool(args.allow_pending)
        )
    except (CliError, apply.ApplyError) as exc:
        print(f"write 失败: {exc}", file=sys.stderr)
        return EXIT_USAGE
    for message in result["messages"]:
        print(f"提示: {message}")
    counts = result["counts"]
    prefix = "[dry-run] " if args.dry_run else ""
    print(
        f"{prefix}write 完成：写入 {counts['written']} / ref_mismatch {counts['ref_mismatch']}"
        f" / capacity_rejected {counts['capacity_rejected']}"
        # `syntax_bad` 必须印：它是「译文/原文结构过不了行级体检」的那一档，条数不出现
        # 在这一行里，人只看到「写入 N / 其余 0」就以为全写回去了 —— 而它同时挡住
        # `write` 的默认放行（非终态 ⇒ 退出码 2），提示与结论对不上。
        f" / syntax_bad {counts['syntax_bad']}"
        f" / file_failed {counts['file_failed']} / 替换 {counts['files_replaced']} 个文件"
        f" → {result['out_dir']}"
    )
    return EXIT_OK if result["ok"] else EXIT_GATE_FAILED


def _run_verify(args: argparse.Namespace) -> int:
    """`verify` 的真实实现。"""
    try:
        root, work = _stage_work(args)
        result = report.run(root, work=work)
    except (CliError, apply.ApplyError) as exc:
        print(f"verify 失败: {exc}", file=sys.stderr)
        return EXIT_USAGE
    for message in result["messages"]:
        print(f"提示: {message}")
    counts = result["counts"]
    # 两个数各带名字 —— `missing` 是「已识别未翻明细」，不是验收门。
    # 残留审计（A+B）必须出现在这一行里：它同样计入全量达标，只印验收门
    # 会让人读成「该翻未翻 0 ⇒ 翻完了」，而 A 桶恰恰是「验收门永远看不见」的那一类。
    print(
        f"verify 完成：已翻 {counts['translated']}"
        f" / 该翻未翻(验收门) {counts['should_translate']}"
        f" / 已识别未翻(明细) {counts['missing']}"
        f" / 仍英文 {counts['still_english']} / 失败态 {counts['failed']}"
        f" / 残留审计(A+B) {counts['audit_residual']}"
        f"（A 漏扫 {counts['audit_missing']} / B 漏写 {counts['audit_unwritten']}"
        f" / C 白名单 {counts['audit_allowed']} / E 未写成 {counts['audit_unsettled']}）"
        f" / 全量段 {'达标' if result['ok'] else '不达标'}"
        f" → {result['out_dir']}"
    )
    return EXIT_OK if result["ok"] else EXIT_GATE_FAILED


def _run_check(args: argparse.Namespace) -> int:
    """`check` 的真实实现：八道闸门 + 缺口清单。"""
    try:
        root, work = _stage_work(args)
        result = check_mod.run(root, work=work)
    except (CliError, check_mod.CheckError, apply.ApplyError) as exc:
        print(f"check 失败: {exc}", file=sys.stderr)
        return EXIT_USAGE
    for message in result["messages"]:
        print(f"提示: {message}")
    counts = result["counts"]
    print(
        f"check 完成：gate={'pass' if result['ok'] else 'blocked'}"
        f" / 条目 {counts['entries']} / {_todo_summary(counts)}"
        f" / 缺口 {len(result['gaps'])} 道 → {result['out_dir']}"
    )
    return EXIT_OK if result["ok"] else EXIT_GATE_FAILED


def _run_dedup(args: argparse.Namespace) -> int:
    """`dedup` 的真实实现：对已有产物重打 primary / alias 标记。

    两步都只碰 `dedup_*` 三个字段：先 `clear()` 摘干净，再 `mark()` 重算 —— 这样
    「上次算错了」与「配置里的 `prompt_version` / `model` 变了」都能靠同一条命令收敛。
    **不写 `stats` 段、不改 `status` / `translation`**（红线：不许删条目、不许动状态机）；
    汇总只走 stderr 一行，不污染阶段摘要的 stdout 格式。
    """
    try:
        root, work = _stage_work(args)
        entries_path = pathlib.Path(scan.out_dir_for(root, work)) / "entries.json"
        payload = entries_mod.load(entries_path)
        cfg = config_mod.load(require_key=False)
        summary = dedup_mod.mark(
            payload["entries"], str(cfg["prompt_version"]), str(cfg["model"])
        )
        entries_mod.save(entries_path, payload)
    except (CliError, entries_mod.EntriesError, config_mod.ConfigError) as exc:
        print(f"dedup 失败: {exc}", file=sys.stderr)
        return EXIT_USAGE
    print(
        f"dedup 完成：primary {summary['primary_groups']} 组 / alias {summary['alias_groups']} 组"
        f"（省 {summary['saved_items']} 条 / {summary['saved_chars']} 字符）→ {entries_path}",
        file=sys.stderr,
    )
    return EXIT_OK


def _run_validate(args: argparse.Namespace) -> int:
    """`validate` 的真实实现：V1–V5 + 整组 / 跨条目扫描。

    `--retry-rejected`：只把 `rejected` / `capacity_rejected` 退回 `todo`，
    随即返回（不进入校验）；摘要行会说明「重置了几条」，下一步要重跑 `translate`。
    """
    try:
        root, work = _stage_work(args)
        result = validate_mod.run(
            root, work=work, retry_rejected=bool(getattr(args, "retry_rejected", False))
        )
    except (CliError, validate_mod.ValidateError, apply.ApplyError) as exc:
        print(f"validate 失败: {exc}", file=sys.stderr)
        return EXIT_USAGE
    for message in result["messages"]:
        print(f"提示: {message}")
    counts = result["counts"]
    if getattr(args, "retry_rejected", False):
        print(
            f"validate --retry-rejected 完成：重置 {counts.get('reset', 0)} 条 → todo"
            f"（下一步请重跑 translate）→ {result['out_dir']}"
        )
        return EXIT_OK
    print(
        f"validate 完成：{counts['entries']} 条 → accepted {counts['accepted']}"
        f" / rejected {counts['rejected']} / 告警 {counts['warnings']} → {result['out_dir']}"
    )
    return EXIT_OK if result["ok"] else EXIT_GATE_FAILED


def _run_translate(args: argparse.Namespace) -> int:
    """`translate` 的真实实现：前置检查 → 切批 → 请求 / 回填 / 落盘。

    `only` 与 `transport` **不挂 CLI**（`--only` 只挂 `run`；`transport`
    仅供测试注入）。缺密钥由 `config.load` 抛 `ConfigError`，按退出码 2 处理。
    """
    try:
        root, work = _stage_work(args)
        backend = getattr(args, "backend", "agent")
        if backend == "api":
            # 预算前置：api 是花钱 / 计量的路线，先让「这一轮体量多大、
            # 值不值得联网」摆在眼前，再决定要不要跑。本轮只算不发请求。
            pre = translate_mod.preflight_plan(root, work)
            if pre["fresh"]:
                print(
                    f"translate --backend api 尚未开始：本轮待译组 {pre['groups']}"
                    f" / 条目 {pre['items']}（估算与建议见 {translate_mod.AGENT_PLAN_FILE}）"
                )
                print(f"  {agentplan.summary_line(pre['plan'])}")
                print(
                    f"agent 路线（不联网、不计量）："
                    f'{config_mod.self_command("translate", "--work", work)}'
                )
                print(
                    f"api 路线（联网、计量）：再跑一次 "
                    f'{config_mod.self_command("translate", "--work", work, "--backend", "api")}'
                    " 即按此体量执行"
                )
                return EXIT_USAGE
        result = translate_mod.run(
            root,
            work=work,
            # 逐批进度走 stderr（可被 `2>/dev/null` 关掉）。进度行还带
            # `attempts=`（本批真实请求数）与 `workers=`（当前并发），`run` 编排同样打开。
            progress=True,
            retry_failed=bool(getattr(args, "retry_failed", False)),
            backend=backend,
        )
    except (CliError, apply.ApplyError) as exc:
        print(f"translate 失败: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except translate_mod.TranslateError as exc:
        print(f"translate 失败: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except config_mod.ConfigError as exc:
        print(f"translate 失败: {exc}", file=sys.stderr)
        return EXIT_USAGE
    for message in result["messages"]:
        print(f"提示: {message}")
    counts = result["counts"]
    # `请求` 一律取**真实请求数**（`counts.requests`，含补发/重出/重试），
    # 「待发组数」另标，两者不再混用同一个词。
    if getattr(args, "backend", "agent") == "agent":
        print(
            f"translate（agent）完成：候选组 {counts['groups']}"
            f" / 已回填 {counts['translated']} 条"
            f" / 待译组 {counts.get('agent_waiting_groups', 0)}"
            f" / 导出批 {counts.get('agent_batches', 0)}"
            f" / 重复覆盖 {counts.get('agent_duplicate_uids', 0)}"
            f" → {result['out_dir']}"
        )
        print(
            f"派工清单 {translate_mod.AGENT_BATCHES_FILE} / "
            f"派工计划 {translate_mod.AGENT_PLAN_FILE} / "
            f"系统提示 {translate_mod.AGENT_SYSTEM_FILE} / "
            f"译文清单 {translate_mod.AGENT_TRANSLATIONS_FILE}（相对产物目录）"
        )
        return EXIT_OK if result["ok"] else EXIT_GATE_FAILED
    print(
        f"translate 完成：组 {counts['groups']} / 请求 {counts.get('requests', 0)}"
        f"（待发组 {counts['requested_groups']}）"
        f" / 缓存命中 {counts['cache_hit_groups']} / 译文 {counts['translated']}"
        f" / 失败 {counts['translate_failed']} / 批 {counts['batches']}"
        # 「缺组」= 补发预算用尽仍没回来的组，保持 todo、下轮重发（不是失败态）。
        # 为 0 也打：有时有有时没有会让人以为字段消失了。
        f" / 重出 {counts['re_emit']} / 缺组 {counts.get('missing_groups', 0)}"
        f" → {result['out_dir']}"
    )
    failed = int(counts.get("translate_failed") or 0)
    if failed:
        # 失败条目的下一步只有一条：原地补发。**不提供「转 agent 派工」的建议** ——
        # 那条路要重新导出、重新排批，为几条失败不值当，也容易把「补发」误读成
        # 「换路线重来」（路线由体量决定，不由失败次数决定）。
        print(
            f"下一步：{config_mod.self_command('translate', '--work', work, '--retry-failed')}"
            f" 补发这 {failed} 条（只重发失败条目，不动已翻的）；补不齐再把清单交主 Agent 手工补"
        )
    return EXIT_OK if result["ok"] else EXIT_GATE_FAILED


# --------------------------------------------------------------------------
# `run` 编排
# --------------------------------------------------------------------------


class _Stop(Exception):
    """`run` 里某阶段判据不过 ⇒ 停止并给出固定修复命令（不向上抛给 `main`）。"""

    def __init__(self, stage: str, exit_code: int, detail: str) -> None:
        self.stage = stage
        self.exit_code = exit_code
        self.detail = detail
        super().__init__(detail)


def _todo_summary(counts: dict) -> str:
    """待翻的两个口径写进摘要行。

    `todo 38（空槽 6，合计 44）` —— 只有前面那个数是「要花钱调模型翻的」，
    后面那句说明剩下的是游戏留下的空槽（翻不出来也不必翻）。缺键时退化成
    只报 `todo N`，保证老产物 / 手工构造的 dict 也能打印。
    """
    total = int(counts.get("todo") or 0)
    if "todo_with_text" not in counts and "todo_empty" not in counts:
        return f"todo {total}"
    with_text = int(counts.get("todo_with_text") or 0)
    empty = int(counts.get("todo_empty") or 0)
    return f"todo {with_text}（空槽 {empty}，合计 {total}）"


def _emit(result: dict) -> None:
    """把某阶段的 `messages` 全部打印（`run` 串行时每阶段都要可见）。"""
    for message in result.get("messages") or []:
        _say(f"  提示: {message}")


def _replay_gate(root: str, work: str) -> dict:
    """重放分支的 `check` 复验：**只比对，不重跑闸门、不重新冻结**。

    三件事：`manifest.gate == "pass"`、`glossary_hash` / `overrides_hash` /
    `registry_hash` 逐项与当前值一致。任一不符 ⇒ 终止并提示先跑常规 `check`
    （不自动重跑：重跑会重新冻结术语表，违背「冻结后改动即终止」）。
    """
    out_dir = scan.out_dir_for(root, work)
    manifest_path = out_dir / "manifest.json"
    if not manifest_path.is_file():
        raise _Stop(
            "check",
            EXIT_USAGE,
            f"缺少 {manifest_path.name}；重放不跳过 scan 的产物校验，请先跑 scan 与 check",
        )
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise _Stop("check", EXIT_USAGE, f"manifest.json 无法读取: {exc}") from exc

    #: 重放分支同样不许跑在 schema 1 产物上（阶段链不存在）。
    schema_problem = scan.schema_error(manifest)
    if schema_problem:
        raise _Stop("check", EXIT_USAGE, schema_problem)

    if str(manifest.get("gate") or "") != "pass":
        raise _Stop(
            "check",
            EXIT_GATE_FAILED,
            f"重放复验：manifest.gate={manifest.get('gate')!r}，须先跑常规 check 至 pass",
        )

    current = {
        "glossary_hash": glossary.frozen_hash(out_dir / "glossary.tsv"),
        "overrides_hash": check_mod.overrides_hash(out_dir),
        "registry_hash": registry.registry_hash(),
    }
    drifted = {
        name: (str(manifest.get(name) or ""), value)
        for name, value in current.items()
        if str(manifest.get(name) or "") != value
    }
    if drifted:
        detail = "；".join(
            f"{name} 记录 {was[:12]}… → 当前 {now[:12]}…"
            for name, (was, now) in sorted(drifted.items())
        )
        raise _Stop(
            "check",
            EXIT_GATE_FAILED,
            f"重放复验：三哈希已变（{detail}）；请先跑常规 check 重新冻结，再重放",
        )
    return {"gate": "pass", "hashes": current, "empty_input": bool(manifest.get("empty_input"))}


def _stage_scan(
    root: str, work: str, mcver: str | None, discard_old: bool = False
) -> dict:
    result = scan.run(root, work=work, mcver=mcver, discard_old=discard_old)
    _say(
        f"scan 完成：条目 {result['counts']['entries']} / {_todo_summary(result['counts'])}"
        f" / unsupported {result['counts']['unsupported']}"
        f" / scan_failed {result['counts']['scan_failed']} → {result['out_dir']}"
    )
    _emit(result)
    return result


def _stage_check(root: str, work: str) -> dict:
    result = check_mod.run(root, work=work)
    _say(
        f"check 完成：gate={'pass' if result['ok'] else 'blocked'}"
        f" / 条目 {result['counts']['entries']} / {_todo_summary(result['counts'])}"
        f" / 缺口 {len(result['gaps'])} 道 → {result['out_dir']}"
    )
    _emit(result)
    if not result["ok"]:
        detail = "；".join(
            f"第 {bucket['no']} 道·{bucket['title']}"
            for bucket in result["gaps"]
        )
        raise _Stop("check", EXIT_GATE_FAILED, f"闸门未过（{detail or '见 report.md'}）")
    return result


def _stage_translate(root: str, work: str, only: Sequence[str] | None, gate_checked: bool) -> dict:
    """`run` 编排里的 translate —— **恒走 api**。

    `run` 跑在同一个进程里，既没有 Agent 工具也没有子代理可派：对它来说 `--backend agent`
    只能导出派工文件然后原地不动，六阶段会永远停在这里。所以这里显式写死 `api`，
    而不是跟随 CLI 的默认值（默认已改成 agent）。要分步走 agent，就别用 `run`。
    """
    result = translate_mod.run(
        root,
        work=work,
        only=only,
        gate_checked=gate_checked,
        progress=True,
        backend="api",
    )
    counts = result["counts"]
    _say(
        f"translate 完成：组 {counts['groups']} / 请求 {counts.get('requests', 0)}"
        f"（待发组 {counts['requested_groups']}）"
        f" / 批 {counts['batches']}（冒烟 1 次，复用则 0 次）"
        f" / 缓存命中 {counts['cache_hit_groups']} / 译文 {counts['translated']}"
        f" / 失败 {counts['translate_failed']} / 重出 {counts['re_emit']}"
        # 缺组不是失败态（保持 todo、下轮重发），但必须在这里能看见 —— 否则这句
        # 印着「失败 0」而 verify 报待翻，人会对不上账。
        f" / 缺组 {counts.get('missing_groups', 0)}"
    )
    _emit(result)
    #: 批次失败只落状态、不中止整轮 —— `run` 也照此，把失败留给 `verify` 判。
    return result


def _stage_validate(root: str, work: str) -> dict:
    result = validate_mod.run(root, work=work)
    counts = result["counts"]
    _say(
        f"validate 完成：{counts['entries']} 条 → accepted {counts['accepted']}"
        f" / rejected {counts['rejected']} / 告警 {counts['warnings']}"
    )
    _emit(result)
    return result


def _stage_write(root: str, work: str) -> dict:
    result = apply.run(root, work=work)
    counts = result["counts"]
    _say(
        f"write 完成：写入 {counts['written']} / ref_mismatch {counts['ref_mismatch']}"
        f" / capacity_rejected {counts['capacity_rejected']}"
        f" / file_failed {counts['file_failed']} / 替换 {counts['files_replaced']} 个文件"
    )
    _emit(result)
    return result


def _stage_verify(
    root: str,
    work: str,
    replay: dict | None,
    export_unsupported: bool,
) -> dict:
    result = report.run(
        root, work=work, replay=replay, export_unsupported=export_unsupported
    )
    counts = result["counts"]
    _say(
        f"verify 完成：已翻 {counts['translated']}"
        f" / 该翻未翻(验收门) {counts['should_translate']}"
        f" / 已识别未翻(明细) {counts['missing']}"
        f" / 仍英文 {counts['still_english']} / 失败态 {counts['failed']}"
        f" → {result['out_dir']}"
    )
    _emit(result)
    return result


def _err(text: str) -> None:
    """错误/停止信息统一走 stderr，并**先 flush**。

    不 flush 会出现「停止原因」排在「run 开始」之前 —— stdout 带缓冲、stderr 不带，
    重定向到同一文件时顺序会颠倒，读日志的人会以为流程没开始就停了。
    """
    print(text, file=sys.stderr, flush=True)


def _say(text: str) -> None:
    """`run` 编排的进度行：同样 flush，与 `_err` 保证同文件重定向时顺序正确。"""
    print(text, flush=True)


def _require_api_for_run(root: str, work: str) -> int:
    """`run` 的两个分支（全量 / `--only` 重放）都只走 api，缺密钥必然断在 translate。

    在 `scan` 之前判：既省掉一次全量盘点，也避免重放分支先把条目表改写一遍再报错。
    分步路线不联网，所以这里报错要把人引到它的第一条命令上。返回退出码（0 = 继续）。
    """
    try:
        config_mod.load(require_key=True)
    except config_mod.ConfigError as exc:
        _err(
            f"run 失败：{exc}\n"
            "本次要跑的是联网入口：`run` 六阶段都走 api，没有 api_key 跑不下去。\n"
            "改走分步路线（不联网、不要密钥），第一条：\n"
            f"  {config_mod.self_command('scan', root, '--work', work)}\n"
            "之后依次：check → translate（默认 --backend agent，只导出派工单）→ "
            "validate → write → verify"
        )
        return EXIT_USAGE
    return 0


def _precheck_before_check(root: str, work: str) -> int:
    """`run` 的前置自检：只跑第 5 / 8 道，不过就停在 `check` 之前。返回退出码（0 = 继续）。

    这两道判的都是「人写的表还没准备好」：术语表空着、候选表裁决没填。`run` 承诺
    「一条命令跑完」，但有候选的图注定在 `check` 停一次 —— 那一次的花费是纯损失，
    而两条 `0.0 s` 的判定已经足够说清「先去填哪张表、填完重跑同一条命令」。
    """
    try:
        result = check_mod.precheck(root, work)
    except check_mod.CheckError as exc:
        _err(f"run 在 check 前停止：{exc}")
        return EXIT_USAGE
    if result["gate"] == check_mod.GATE_PASS:
        return 0
    tables = {
        5: "产物目录下的 `glossary.tsv`（两列 原文<TAB>译文，可为空文件；候选表见同目录 "
        "`glossary.candidates.tsv`）",
        8: "`lists/keep-candidates.tsv`（第五列「裁决」只认 `保留` / `照翻`）",
    }
    for bucket in result["gaps"]:
        _err(
            f"run 在 check 之前停止：第 {bucket['no']} 道·{bucket['title']} 未过"
            f"（{len(bucket['items'])} 项）"
        )
        for item in list(bucket["items"])[:5]:
            _err(f"  - {item}")
        if len(bucket["items"]) > 5:
            _err(f"  - …（其余 {len(bucket['items']) - 5} 项见 lists/gate-{bucket['no']}.txt）")
        _err(f"  去填：{tables.get(int(bucket['no']), '见上')}")
    _err(f"修复命令：{config_mod.self_command('run', root, '--work', work)}")
    return EXIT_GATE_FAILED


def _run_pipeline(args: argparse.Namespace) -> int:
    """`run <路径>`：串六阶段，任一不过即停并给出固定修复命令。"""
    root = args.path
    work = args.work
    only = list(args.only) if getattr(args, "only", None) else None

    replay: dict | None = None
    _say(f"run 开始：{root}（产物根 {work}）")
    code = _require_api_for_run(root, work)
    if code:
        return code

    if only:
        #  重放：跳过 scan、check 只复验、按起始阶段截取流水线后缀。
        out_dir = scan.out_dir_for(root, work)
        entries_path = out_dir / "entries.json"
        if not entries_path.is_file():
            _err(
                f"run 失败：--only 重放不跳过 scan 的产物校验，缺少 {entries_path}"
                f"；请先跑 scan 与 check",
            )
            return EXIT_USAGE
        # 先复验、后改写：`_replay_gate` 只读 manifest 与三个哈希，判不过就停。放在
        # `prepare_replay` 之前，才不会「已把条目退回 todo、才发现术语表被改过」。
        try:
            _replay_gate(root, work)
        except _Stop as stop:
            _err(f"run 在 {stop.stage} 停止：{stop.detail}")
            return stop.exit_code
        _say("check 复验：gate=pass，三哈希未变（不重跑闸门、不重新冻结术语表）")
        try:
            payload = entries_mod.load(entries_path)
            replay = entries_mod.prepare_replay(payload, only)
            entries_mod.save(entries_path, payload)
            dropped = entries_mod.drop_rejects(out_dir / "rejects.json", replay["expanded"])
        except entries_mod.EntriesError as exc:
            _err(f"run 失败：{exc}")
            return EXIT_USAGE
        _say(
            f"run 重放：uid {len(replay['uids'])} 个 → 扩展到 {len(replay['expanded'])} 条"
            f" / 组 {replay['groups']} 个 / 起始阶段 {replay['start']}"
            + (f" / 移除 rejects 旧记录 {dropped} 行" if dropped else "")
        )
        stages = (
            ("translate", "validate", "write", "verify")
            if replay["start"] == "translate"
            else ("write", "verify")
        )
        if replay["start"] == "write":
            _say("起始阶段为 write（syntax_bad）：跳过 translate，不重调 API")
    else:
        stages = STAGES
        try:
            _stage_scan(root, work, args.mcver, discard_old=bool(args.discard_old))
        except (scan.ScanError, config_mod.ConfigError) as exc:
            _err(f"run 在 scan 停止：{exc}")
            return EXIT_USAGE
        # `scan` 之后、`check` 之前的前置自检：第 5 / 8 道判的是「人填了没有」，
        # 两条都是 0.0 s，却能在花掉一次全量 check（实测 63.9 s）之前说清「先去填表」。
        # 判据一条不放宽 —— `check` 阶段仍按原样全跑。
        code = _precheck_before_check(root, work)
        if code:
            return code

    results: dict = {}
    for name in stages:
        if name == "scan":
            continue  # 常规路径已在上面跑过
        try:
            if name == "check":
                results[name] = _stage_check(root, work)
            elif name == "translate":
                results[name] = _stage_translate(root, work, only, gate_checked=bool(only))
            elif name == "validate":
                results[name] = _stage_validate(root, work)
            elif name == "write":
                results[name] = _stage_write(root, work)
            elif name == "verify":
                results[name] = _stage_verify(
                    root, work, replay, bool(args.export_unsupported)
                )
        except _Stop as stop:
            _err(f"run 在 {stop.stage} 停止：{stop.detail}")
            _print_fix(stop.stage, root, work, replay)
            return stop.exit_code
        except config_mod.ConfigError as exc:
            _err(f"run 在 {name} 停止：{exc}")
            return EXIT_USAGE
        except (
            check_mod.CheckError,
            translate_mod.TranslateError,
            validate_mod.ValidateError,
            apply.ApplyError,
            scan.ScanError,
            entries_mod.EntriesError,
        ) as exc:
            _err(f"run 在 {name} 停止：{exc}")
            return EXIT_USAGE

    # `verify` 是唯一验收口径（首句）：成否由它的 `ok` 给出，`run` 不自行改判、
    # 也不看 `stats.json` 计数（那只是它的输入之一）。
    ok = bool((results.get("verify") or {}).get("ok"))
    if ok:
        _say(f"run 完成：{'重放集合' if replay else '全量'}达标（verify 判据通过）")
        return EXIT_OK
    _err(
        f"run 未达标：{'重放集合' if replay else '全量'}存在失败态或该翻未翻，"
        "判据见 report.md 的达标状态段",
    )
    _print_fix("verify", root, work, replay)
    return EXIT_GATE_FAILED


def _print_fix(stage: str, root: str, work: str, replay: dict | None) -> None:
    """每个停止点给一条**可直接粘贴**的固定命令（末句）。"""
    base = config_mod.self_command("run", root, "--work", work)
    if stage == "verify":
        fix = (
            f"按 report.md「未完成组（供 --only）」抄 uid 后重放：{base} --only <uid>"
            if not replay
            else f"{base} --only {' '.join(str(u) for u in replay.get('uids') or [])}"
        )
    elif stage == "check":
        fix = f"{base}（闸门缺口修完后重跑；缺口清单见 report.md「闸门缺口清单」）"
    elif stage in ("translate", "validate", "write"):
        fix = f"按 report.md「未完成组（供 --only）」抄 uid 后重放：{base} --only <uid>"
    else:
        fix = base
    _err(f"修复命令：{fix}")


def main(argv: Sequence[str] | None = None) -> int:
    raw: List[str] = list(sys.argv[1:] if argv is None else argv)
    parser = build_parser()
    if not raw:
        parser.print_usage(sys.stderr)
        print(
            "缺少子命令；合法命令: " + " / ".join(COMMANDS),
            file=sys.stderr,
        )
        return EXIT_USAGE
    args = parser.parse_args(raw)
    if args.command not in COMMANDS:
        parser.print_usage(sys.stderr)
        return EXIT_USAGE
    global _CURRENT_COMMAND
    _CURRENT_COMMAND = args.command  # 错误文案据此拼出可粘贴的下一步
    guard = _work_guard(args)
    if guard:
        print(guard, file=sys.stderr)
        return EXIT_USAGE
    if args.command == "scan":
        return _run_scan(args)
    if args.command == "check":
        return _run_check(args)
    if args.command == "translate":
        return _run_translate(args)
    if args.command == "validate":
        return _run_validate(args)
    if args.command == "write":
        return _run_write(args)
    if args.command == "verify":
        return _run_verify(args)
    if args.command == "run":
        return _run_pipeline(args)
    if args.command == "dedup":
        return _run_dedup(args)
    # 上面已按 `COMMANDS` 全表分发过一遍；这里兜底返回用法错误，免得以后加了命令
    # 却忘了接 handler 时静默返回 0、看起来像成功。
    return EXIT_USAGE


if __name__ == "__main__":
    sys.exit(main())
