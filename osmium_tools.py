"""Portable Osmium task definitions and execution."""
import argparse
from collections import deque
import json
import os
import shlex
from pathlib import Path
import subprocess
import tempfile

from pbf_clip import osmium_executable, clip_pbf

OPERATIONS = {
    "裁剪": ("extract", "GeoJSON 多边形", ".pbf"),
    "标签筛选": ("tags-filter", "空格分隔标签，例如 w/building w/highway", ".pbf"),
    "合并": ("merge", "输入文件须按类型和 ID 排序", ".pbf"),
    "引用检查": ("check-refs", "同时检查 relation 成员", ""),
    "文件信息": ("fileinfo", "完整扫描对象数量、时间和范围", ""),
    "格式转换": ("cat", "输出扩展名决定格式，例如 .pbf / .osm / .opl", ".osm"),
    "GeoJSON 导出": ("export", "导出点、线、面", ".geojson"),
    "标签统计": ("tags-count", "可选标签名，空格分隔", ""),
    "对象提取": ("getid", "对象 ID，例如 n123 w456 r789，包含依赖", ".pbf"),
    "数据排序": ("sort", "按对象类型及 ID 排序", ".pbf"),
    "增量更新": ("apply-changes", "首个文件为底图，后续为 .osc 变更文件", ".pbf"),
    "差异比较": ("diff", "选择两份数据，差异输出至日志", ""),
    "生成变更": ("derive-changes", "旧数据在前，新数据在后", ".osc"),
    "历史筛选": ("time-filter", "ISO 时间或起止时间，例如 2026-01-01T00:00:00Z", ".pbf"),
}


def form_for(operation):
    command, hint, suffix = OPERATIONS[operation]
    inputs = {
        "merge": "多个已排序 OSM 文件",
        "apply-changes": "底图 OSM 文件",
        "diff": "旧数据文件",
        "derive-changes": "旧数据文件",
        "time-filter": "历史 OSM 文件",
    }.get(command, "输入 OSM 文件")
    parameter = {
        "tags-filter": "标签表达式",
        "tags-count": "标签名（可选）",
        "getid": "对象 ID",
        "time-filter": "时间 / 起止时间",
    }.get(command, "")
    output = {
        "export": "输出 GeoJSON",
        "derive-changes": "输出变更 .osc",
        "cat": "输出 .pbf / .osm / .opl",
    }.get(command, "输出 PBF") if suffix else ""
    secondary = {"apply-changes": "变更文件（可多选）", "diff": "新数据文件", "derive-changes": "新数据文件"}.get(command, "")
    return dict(input=inputs, secondary=secondary, parameter=parameter, output=output,
                polygon=command == "extract", suffix=suffix, hint=hint)


def command_for(operation, inputs, parameter):
    if operation not in OPERATIONS:
        raise ValueError("请选择 OSMIUM 功能")
    command = OPERATIONS[operation][0]
    minimum = 2 if command in {"merge", "apply-changes", "diff", "derive-changes"} else 1
    if len(inputs) < minimum or (minimum == 1 and len(inputs) != 1):
        raise ValueError(f"该功能需要{'至少两个' if minimum == 2 else '一个'}输入文件")
    if command in {"diff", "derive-changes"} and len(inputs) != 2:
        raise ValueError("比较需要两个输入文件")
    for source in inputs:
        if not Path(source).is_file():
            raise ValueError(f"找不到输入文件 {source}")
    args = [command, *(str(Path(source).resolve()) for source in inputs)]
    if command == "extract":
        if not Path(parameter).is_file():
            raise ValueError("请选择裁剪 GeoJSON")
        args += ["-p", parameter, "--strategy=complete_ways"]
    elif command in {"tags-filter", "getid", "time-filter", "tags-count"}:
        tokens = shlex.split(parameter)
        if any(token.startswith("-") for token in tokens):
            raise ValueError("功能参数请填写标签、对象 ID 或时间")
        if not tokens and command != "tags-count":
            raise ValueError("请填写功能参数")
        if command == "time-filter" and len(tokens) > 2:
            raise ValueError("请填写一个时间或两个起止时间")
        args += tokens
        if command == "getid":
            args.append("-r")
    elif command == "fileinfo":
        args.append("-e")
    elif command == "check-refs":
        args += ["-r", "-i"]
    return args


def validate_output(operation, inputs, output, parameter=""):
    suffix = OPERATIONS[operation][2]
    if not suffix:
        return
    if not output:
        raise ValueError("请选择输出文件")
    destination = Path(output).resolve()
    protected = list(inputs) + ([parameter] if operation == "裁剪" else [])
    if any(destination == Path(source).resolve() or
           (destination.exists() and os.path.samefile(destination, source)) for source in protected):
        raise ValueError("输出不能覆盖输入")
    allowed = (".pbf", ".osm", ".opl", ".osm.gz", ".opl.gz", ".osm.bz2") if operation == "格式转换" else (suffix,)
    if not str(destination).lower().endswith(allowed):
        raise ValueError("输出扩展名应为 " + " / ".join(allowed))


def run(operation, inputs, parameter, output):
    args = command_for(operation, inputs, parameter)
    validate_output(operation, inputs, output, parameter)
    executable = osmium_executable()
    if executable is None:
        raise ValueError("缺少包内 bin/osmium/osmium.exe")
    if operation == "裁剪":
        return clip_pbf(inputs[0], parameter, output, progress=lambda s: print(s, flush=True))
    needs_output = bool(OPERATIONS[operation][2])
    temporary = None
    if needs_output:
        destination = Path(output).resolve()
        destination.parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix=".osmium-", suffix="".join(destination.suffixes), dir=destination.parent)
        os.close(fd)
        temporary = Path(name)
        args += ["-O", "-o", str(temporary)]
    environment = os.environ.copy()
    environment["PATH"] = str(executable.parent) + os.pathsep + environment.get("PATH", "")
    try:
        details = deque(maxlen=20)
        with subprocess.Popen(
                [str(executable), *args], env=environment,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace",
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0) as process:
            for line in process.stdout:
                print(line, end="", flush=True)
                details.append(line.rstrip())
            code = process.wait()
        if operation == "引用检查" and code == 1:
            raise RuntimeError("引用检查发现缺失的节点、路径或关系成员（退出码 1）。"
                               "请查看上方缺失对象 ID 和统计，裁剪数据可能未保留完整关系成员。")
        # Osmium diff uses exit 1 to indicate differences.
        if code and not (operation == "差异比较" and code == 1):
            raise RuntimeError(f"Osmium 退出码 {code}\n" + "\n".join(details))
        if operation == "引用检查":
            print("引用检查通过，未发现缺失引用。", flush=True)
        elif operation == "差异比较":
            print("比较完成，发现差异。" if code == 1 else "比较完成，数据一致。", flush=True)
        if temporary:
            os.replace(temporary, destination)
            print(f"已输出 {destination}", flush=True)
    finally:
        if temporary:
            temporary.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--operation", required=True)
    parser.add_argument("--inputs", required=True, help="JSON path array")
    parser.add_argument("--parameter", default="")
    parser.add_argument("--out", default="")
    args = parser.parse_args()
    try:
        run(args.operation, json.loads(args.inputs), args.parameter, args.out)
    except Exception as error:
        print(f"OSMIUM 失败 {error}", flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
