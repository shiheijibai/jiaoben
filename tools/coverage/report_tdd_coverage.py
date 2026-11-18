"""在 WSL 将板端覆盖率数据与构建产物配对并生成报告。"""

import json
import os
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from collections import defaultdict
from pathlib import Path, PurePosixPath
from threading import Event, Thread

from coverage_progress import show_progress, write_progress

sys.path.insert(0, str(Path(__file__).parent.parent))
from patch_utils import write_atomic

SUITE_INDEX_DIR = Path(__file__).parent / "suite-index"
COVERAGE_ERRORS = (OSError, ValueError, EOFError, tarfile.TarError)
SOURCE_EXCLUDES = ("*/moduletest/*", "*/systemtest/*", "*/test/*", "*/tests/*", "*/unittest/*", "*.h")
COVERAGE_OPTIONS = ("--branch-coverage", "--rc", "derive_function_end_line=0", "--rc", "check_data_consistency=0")

# 按相对路径和文件头检查 .gcda 与 .gcno 是否来自同一次编译。
def check_gcno(data_dir, notes_dir) -> bool:
    found = False
    for data in data_dir.rglob("*.gcda"):
        found = True
        relative = data.relative_to(data_dir)
        note = notes_dir / relative.with_suffix(".gcno")
        if not note.is_file():
            raise ValueError(f"{relative} 缺少对应的编译文件：{note}")
        with data.open("rb") as data_stream, note.open("rb") as note_stream:
            data_header, note_header = data_stream.read(12), note_stream.read(12)
        if (len(data_header) != 12 or len(note_header) != 12
                or (data_header[:4], note_header[:4]) not in ((b"adcg", b"oncg"), (b"gcda", b"gcno"))
                or data_header[4:] != note_header[4:]):
            raise ValueError(f"覆盖率文件与本次编译不匹配：{relative}")
    return found

# 先在临时目录解包并检查配对，再移入采集目录。
def unpack_coverage(archive, notes_dir) -> None:
    data_dir = archive.parent
    with tempfile.TemporaryDirectory(dir=data_dir) as temporary:
        staging = Path(temporary)
        with tarfile.open(archive, "r:") as data:
            for entry in data:
                parts = PurePosixPath(entry.name).parts
                if not parts or parts[0] != "obj" or ".." in parts or "\\" in entry.name or ":" in entry.name:
                    raise ValueError(f"覆盖率归档中的路径无效：{entry.name}")
                if entry.isdir():
                    continue
                target = staging.joinpath(*parts[1:])
                if not entry.isfile() or target.suffix != ".gcda":
                    raise ValueError(f"覆盖率归档中有非预期文件：{entry.name}")
                target.parent.mkdir(parents=True, exist_ok=True)
                with data.extractfile(entry) as source, target.open("xb") as output:
                    shutil.copyfileobj(source, output)
        if not check_gcno(staging, notes_dir):
            raise ValueError("板端未生成 .gcda。")
        children = sorted(staging.iterdir())
        if any((data_dir / child.name).exists() for child in children):
            raise ValueError(f"覆盖率目录已有同名文件，无法解包：{data_dir}")
        for child in children:
            child.rename(data_dir / child.name)
    archive.unlink()

# 运行报告工具，将命令和输出写入 LCOV 日志。
def run_tool(log, tool, *args) -> None:
    command = [f"/usr/bin/{tool}", *COVERAGE_OPTIONS, *map(str, args)]
    with log.open("a", encoding="utf-8") as stream:
        print(shlex.join(command), file=stream, flush=True)
        result = subprocess.run(command, env={**os.environ, "LC_ALL": "C"}, stdout=stream, stderr=subprocess.STDOUT)
        print(file=stream)
    if result.returncode:
        raise ValueError(f"{tool} 执行失败，退出码 {result.returncode}。详见 {log}")

# 随采集进度读取完整的归档，采集结束后处理剩余归档。
def received_archives(data_root, collector):
    seen = set()
    while True:
        finished = collector.poll() is not None
        archives = set(data_root.glob("*/coverage.tar"))
        archives.update(data_root.glob("services/*/coverage.tar"))
        pending = archives - seen
        seen.update(pending)
        yield from sorted(pending)
        if finished:
            return
        if not pending:
            time.sleep(0.5)

# 逐份整理已回收的数据，保留成功的 LCOV 记录。
def capture_traces(code_dir, data_root, staging, log, llvm_cov, collector, progress):
    build_dir = code_dir / "out/rk3568"
    notes_dir = build_dir / "obj"
    failed = False
    traces = {}
    for index, archive in enumerate(received_archives(data_root, collector), 1):
        capture = archive.parent
        relative = capture.relative_to(data_root)
        write_progress("parse", relative.as_posix(), progress)
        try:
            unpack_coverage(archive, notes_dir)
            trace = staging / f"{index}.info"
            run_tool(log, "lcov", "--capture", "--parallel",
                     "--directory", capture, "--build-directory", notes_dir, "--base-directory", build_dir,
                     "--gcov-tool", llvm_cov, "--gcov-tool", "gcov",
                     "--ignore-errors", "unsupported,unsupported,format,unused",
                     "--erase-functions", r"^__cxx_global_var_init(?:\..*)?$",
                     "--include", f"{code_dir}/*", "--filter", "range,region,branch_region", "--output-file", trace)
            traces[relative] = trace
        except COVERAGE_ERRORS as error:
            failed = True
            message = f"错误：无法整理 {relative} 的覆盖率：{error}"
            with log.open("a", encoding="utf-8") as stream:
                stream.write(message + "\n")
            write_progress("message", message, progress)
        # 常驻服务数据另行统计，单测汇总只计测试套。
        write_progress("parse_finished", relative in traces if len(relative.parts) == 1 else None, progress)
    if not traces:
        raise ValueError(f"没有可生成报告的覆盖率数据：{data_root}")
    return traces, failed

# 全量更新仅保留本次命中的记录。
# def save_suite_index(code_dir, part, traces):
#     hits = defaultdict(set)
#     for capture, trace in traces.items():
#         if len(capture.parts) != 1:
#             continue
#         with trace.open(encoding="utf-8") as stream:
#             source = None
#             for line in stream:
#                 if line.startswith("SF:"):
#                     source = Path(line[3:].rstrip("\n"))
#                 elif line.startswith("LH:") and source and code_dir in source.parents and int(line[3:]) > 0:
#                     hits[source.relative_to(code_dir).as_posix()].add(capture.name)

#     SUITE_INDEX_DIR.mkdir(parents=True, exist_ok=True)
#     destination = SUITE_INDEX_DIR / f"{part}.json"
#     if not destination.exists():
#         destination.write_text("{}", encoding="utf-8")
#     records = {source: sorted(suites) for source, suites in hits.items()}
#     write_atomic(destination, json.dumps(records, ensure_ascii=False))

# 增量更新保留本次未出现的源码记录。
def save_suite_index(code_dir, part, traces):
    hits = defaultdict(set)
    for capture, trace in traces.items():
        if len(capture.parts) != 1:
            continue
        with trace.open(encoding="utf-8") as stream:
            source = None
            for line in stream:
                if line.startswith("SF:"):
                    source = Path(line[3:].rstrip("\n"))
                elif line.startswith("LH:") and source and code_dir in source.parents:
                    suites = hits[source.relative_to(code_dir).as_posix()]
                    if int(line[3:]) > 0:
                        suites.add(capture.name)

    SUITE_INDEX_DIR.mkdir(parents=True, exist_ok=True)
    destination = SUITE_INDEX_DIR / f"{part}.json"
    if not destination.exists():
        destination.write_text("{}", encoding="utf-8")
    records = json.loads(destination.read_text(encoding="utf-8"))
    for source, suites in hits.items():
        if suites:
            records[source] = sorted(suites)
        else:
            records.pop(source, None)

    write_atomic(destination, json.dumps(records, ensure_ascii=False))

# 将选择的文件和目录整理为 LCOV 源码匹配规则。
def source_patterns(code_dir, sources):
    patterns = []
    for source in map(Path, sources):
        if source != code_dir and code_dir not in source.parents:
            raise ValueError(f"源码路径不在源码目录内：{source}")
        if source.is_dir():
            patterns.append(f"{source}/*")
        else:
            patterns.append(str(source))
    return list(dict.fromkeys(patterns)) or [f"{code_dir}/*"]

# 边采集边整理覆盖率，采集结束后合并并生成报告。
def main() -> int:
    code_dir, target, result_dir, hdc_path, full_part, *sources = sys.argv[1:]
    code_dir, result_dir = Path(code_dir), Path(result_dir)

    patterns = source_patterns(code_dir, sources)

    llvm_cov = code_dir / "prebuilts/clang/ohos/linux-x86_64/llvm/bin/llvm-cov"
    if not llvm_cov.is_file():
        raise ValueError(f"未找到 WSL 的 llvm-cov：{llvm_cov}")
    data_root = result_dir / "gcda"
    log = result_dir / "logs" / "lcov.log"
    log.parent.mkdir(exist_ok=True)
    log.write_text("", encoding="utf-8")

    collect_script = Path(__file__).with_name("collect_tdd_coverage.py")
    with tempfile.TemporaryDirectory(dir=result_dir) as temporary:
        staging = Path(temporary)
        progress_path = staging / "progress.jsonl"
        command = [sys.executable, "-B", collect_script, code_dir, target, result_dir, hdc_path]
        print("正在准备覆盖率采集。")
        with progress_path.open("a", encoding="utf-8") as progress, subprocess.Popen(command, stdout=progress) as collector:
            finished = Event()
            monitor = Thread(target=show_progress, args=(progress_path, finished))
            monitor.start()
            try:
                traces, failed = capture_traces(code_dir, data_root, staging, log, llvm_cov, collector, progress)
            finally:
                try:
                    if collector.poll() is None:
                        collector.terminate()
                    collector.wait()
                finally:
                    finished.set()
                    monitor.join()
        trace_paths = [traces[path] for path in sorted(traces, key=lambda path: (len(path.parts), path))]
        all_sources = trace_paths[0]
        if len(traces) > 1:
            print(f"正在合并 {len(traces)} 份覆盖率数据。")
            all_sources = staging / "merged.info"
            inputs = [argument for trace in trace_paths for argument in ("--add-tracefile", trace)]
            # 缺少 Memory::Process 时，LCOV 通过 /proc 获取进程内存。
            run_tool(log, "lcov", "--parallel", "--rc", "memory_percentage=75",
                     "--ignore-errors", "package", *inputs, "--output-file", all_sources)

        excludes = (*SOURCE_EXCLUDES, f"{code_dir}/prebuilts/*", f"{code_dir}/out/*")
        filters = [argument for pattern in excludes for argument in ("--exclude", pattern)]
        html = staging / "report"
        html.mkdir()
        trace = html / "coverage.info"
        run_tool(log, "lcov", "--extract", all_sources, *patterns, *filters,
                 "--filter", "branch,branch_region",
                 "--ignore-errors", "unused,unused", "--output-file", trace)
        print("正在生成覆盖率网页。")
        run_tool(log, "genhtml", trace, "--parallel", 8, "--hierarchical",
                 "--prefix", code_dir, "--title", "TDD 覆盖率", "--output-directory", html)
        if not (html / "index.html").is_file():
            raise ValueError(f"未生成覆盖率报告。详见 {log}")

        report_dir = result_dir / "report"
        html.rename(report_dir)
        if full_part:
            try:
                save_suite_index(code_dir, full_part, traces)
            except (OSError, ValueError) as error:
                print(f"警告：无法保存全量覆盖率记录：{error}", file=sys.stderr)
    print(f"覆盖率报告：{report_dir / 'index.html'}")
    return int(failed or collector.returncode != 0)

sys.stdout.reconfigure(line_buffering=True)
try:
    raise SystemExit(main())
except COVERAGE_ERRORS as error:
    print(f"错误：{error}", file=sys.stderr)
    raise SystemExit(1)
