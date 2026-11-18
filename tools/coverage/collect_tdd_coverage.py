"""在 WSL 调用 Windows HDC 运行板端单测并回收覆盖率数据。"""

import json
import mmap
import re
import shlex
import subprocess
import sys
import tempfile
import time
from collections import defaultdict
from functools import lru_cache, partial
from pathlib import Path, PurePosixPath
from xml.etree import ElementTree

from coverage_progress import write_progress

COVERAGE_ERRORS = (OSError, ValueError, subprocess.SubprocessError)

# 检查二进制中是否嵌有本次构建的覆盖率路径。
@lru_cache(maxsize=None)
def has_coverage(executable, build_dir):
    gcda_path = rb"\0%s/[^\0]+\.gcda\0" % re.escape(bytes(build_dir / "obj"))
    with executable.open("rb") as stream, mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as binary:
        return re.search(gcda_path, binary) is not None

# 在 WSL 调用 Windows HDC 并检查执行结果。
def run_hdc(executable, *args, timeout=None):
    command = [str(executable)]
    for argument in args:
        if isinstance(argument, Path):
            # 只有电脑端文件路径需要转成 Windows 格式。
            argument = subprocess.check_output(["wslpath", "-w", str(argument)], text=True).strip()
        command.append(argument)
    result = subprocess.run(
        command, cwd="/mnt/c", encoding="utf-8", errors="replace",
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout,
    )
    output = result.stdout
    if result.returncode or re.search(r"(?m)^\s*\[Fail\]", output):
        raise ValueError(output.strip() or f"HDC 执行失败，退出码 {result.returncode}。")
    return output

# 执行板端命令并检查板端退出码。
def run_device(hdc, command, timeout=30):
    output = hdc("shell", command + "\nprintf '\\nCOVERAGE_EXIT=%s\\n' \"$?\"", timeout=timeout)
    body, _, status = output.rpartition("\nCOVERAGE_EXIT=")
    if status.strip() != "0":
        raise ValueError(body.strip() or "板端命令执行失败。")
    return body.strip()

# 采集操作失败时最多重试三次，记录失败原因和重试结果。
def retry_collection(log_path, action, operation, *args, **kwargs):
    max_retries = 3
    for attempt in range(max_retries + 1):
        try:
            result = operation(*args, **kwargs)
        except (OSError, ValueError) as error:
            if attempt == max_retries:
                raise
            with log_path.open("a", encoding="utf-8") as stream:
                print(f"\n{action}失败：{error}。开始第 {attempt + 1}/{max_retries} 次重试。", file=stream)
            continue
        if attempt:
            with log_path.open("a", encoding="utf-8") as stream:
                print(f"{action}第 {attempt} 次重试成功。", file=stream)
        return result

# 检查路径是否位于指定目录范围内。
def is_within(path, root):
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True

# 读取 JSON 配置，文件缺失时返回空字典。
def read_config(path):
    if not path.is_file():
        return {}
    return json.loads(path.read_text(encoding="utf-8-sig"))

# 从 ELF 头读取位数、字节序和机器类型。
@lru_cache(maxsize=None)
def elf_abi(path):
    with path.open("rb") as stream:
        header = stream.read(20)
    return header[4:6] + header[18:20] if header.startswith(b"\x7fELF") and len(header) == 20 else None

# 按部件的安装清单查找可随测试套下发的动态库。
def find_part_libraries(build_dir, part, part_path):
    candidates = defaultdict(dict)
    if not part_path:
        return candidates

    obj_root = build_dir / "obj"
    part_root = (obj_root / part_path).resolve()
    if not is_within(part_root, obj_root):
        return candidates

    for manifest in part_root.rglob("*_module_info.json"):
        entry = read_config(manifest)
        if entry.get("part_name") != part or entry.get("install_enable") is False:
            continue
        library = build_dir / entry.get("source", "")
        if library.suffix != ".so":
            continue
        destinations = tuple(dest for dest in entry.get("dest", [])
                             if dest.startswith(("system/", "vendor/", "sys_prod/", "system_ext/")))
        if not destinations:
            continue
        library = library.resolve()
        if is_within(library, build_dir) and library.is_file():
            candidates[library.name][library] = destinations
    return candidates

# 从 ELF 动态段提取直接依赖的库名。
@lru_cache(maxsize=None)
def needed_libraries(readelf, binary):
    output = subprocess.run([str(readelf), "-d", str(binary)], capture_output=True,
                            encoding="utf-8", errors="replace", check=True).stdout
    return tuple(re.findall(r"\(NEEDED\).*\[([^\]]+)\]", output))

# 按测试程序的依赖筛选架构匹配的插桩库。
def find_coverage_libraries(executable, build_dir, readelf, candidates):
    if not candidates:
        return []
    abi = elf_abi(executable)
    pending, seen, libraries = [executable], set(), []
    while pending:
        for name in needed_libraries(readelf, pending.pop()):
            if name in seen:
                continue
            seen.add(name)
            matches = set()
            for library in candidates.get(name, []):
                if elf_abi(library) != abi or not abi:
                    continue
                try:
                    if has_coverage(library, build_dir):
                        matches.add(library)
                except ValueError:
                    continue
            if len(matches) > 1:
                raise ValueError(f"依赖 {name} 对应多个插桩库，无法确定使用哪一个。")
            if matches:
                library = matches.pop()
                libraries.append((library, candidates[name][library]))
                pending.append(library)
    return libraries

# 读取测试配置中的资源推送清单。
def suite_resources(executable, build_dir):
    root = build_dir / "tests"
    for directory in executable.parents:
        if directory == root:
            break
        resource_dir = directory / "resource"
        config = next((resource_dir / name for name in ("harmony_test.xml", "ohos_test.xml")
                       if (resource_dir / name).is_file()), None)
        if not config:
            continue
        for target in ElementTree.parse(config).iter("target"):
            name = target.get("name")
            if not name or not executable.name.startswith(name):
                continue
            resource_dir = resource_dir.resolve()
            resources = []
            for option in target.findall("preparer/option"):
                kind = option.get("name")
                if kind != "push":
                    raise ValueError(f"覆盖率模式暂不支持测试资源操作：{kind}，配置：{config}")
                source, arrow, destination = option.get("value", "").partition("->")
                source = (resource_dir / source.strip()).resolve()
                destination = PurePosixPath(destination.strip())
                if (not arrow or not is_within(source, resource_dir) or not source.exists()
                        or not is_within(destination, "/data") or ".." in destination.parts):
                    raise ValueError(f"测试资源路径无效：{option.get('value')}，配置：{config}")
                resources.append((source, destination))
            return resources
    return []

# 首次等待板端测试结束，连接提前返回时继续查询本次执行结果。
def run_suite_test(hdc, program, device_dir, log_path):
    # 框架是900秒，根据实际修改。
    timeout = 1800
    deadline = time.monotonic() + timeout
    directory = shlex.quote(device_dir)
    finish = "printf '\\nTDD_TEST_EXIT=%s\\n' \"$?\" >|test.exit.tmp && mv test.exit.tmp test.exit"
    test = f"{program}; {finish}"
    # 脱离 HDC 会话并保护板端日志。启动器失败时也保存退出码。
    start = (f"cd {directory} || exit 1; if [ ! -e test.log ]; then "
             f"(set -C; {{ nohup setsid sh -c {shlex.quote(test)} || {{ {finish}; }}; }} "
             ">test.log 2>&1 </dev/null) & ")
    result = "if [ -f test.exit ]; then cat test.log test.exit; fi"

    def read_result(wait=False):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        wait_command = "wait $!; " if wait else ""
        try:
            output = run_device(hdc, f"{start}{wait_command}fi; {result}", timeout=remaining if wait else min(15, remaining))
        except subprocess.TimeoutExpired as error:
            if time.monotonic() >= deadline:
                return None
            raise ValueError("查询板端测试结果超时") from error
        if not output:
            return None
        status = re.search(r"(?:^|\n)TDD_TEST_EXIT=(\d+)\Z", output)
        if status is None:
            raise ValueError("HDC 未返回完整的测试结果，缺少测试退出码")
        return output, int(status[1])

    try:
        outcome = read_result(wait=True)
    except (OSError, ValueError) as error:
        with log_path.open("a", encoding="utf-8") as stream:
            reason = str(error).partition("\n")[0]
            print(f"首次读取测试结果失败，继续查询板端：{reason}", file=stream)
        outcome = None
    while outcome is None and time.monotonic() < deadline:
        outcome = retry_collection(log_path, "查询测试结果", read_result)
        if outcome is None:
            time.sleep(min(5, max(0, deadline - time.monotonic())))
    if outcome is not None:
        return outcome

    try:
        output = run_device(hdc, f"cat {directory}/test.log", timeout=15)
    except COVERAGE_ERRORS:
        output = ""
    if output:
        with log_path.open("a", encoding="utf-8") as stream:
            print(output, file=stream)
    raise ValueError(f"测试执行超时（{timeout} 秒），运行日志：{log_path}")

# 下发测试程序、资源和库，运行测试并回收覆盖率。
def collect(hdc, executable, build_dir, libraries, resources, data_dir, log_path, device_dir):
    target = executable.name
    directories, files = set(), []
    for source, destination in resources:
        if source.is_dir():
            destination /= source.name
            for entry in sorted(source.rglob("*")):
                remote = destination / entry.relative_to(source).as_posix()
                if entry.is_dir():
                    directories.add(remote)
                elif entry.is_file():
                    directories.add(remote.parent)
                    files.append((entry, remote.parent))
        else:
            directories.add(destination)
            files.append((source, destination))
    if directories:
        run_device(hdc, "mkdir -p " + " ".join(shlex.quote(directory.as_posix()) for directory in sorted(directories)))
    for source, destination in files:
        hdc("file", "send", source, destination.as_posix() + "/")
    library_env = ""
    if libraries:
        run_device(hdc, f"mkdir '{device_dir}/lib'")
        for library, _ in libraries:
            hdc("file", "send", library, f"{device_dir}/lib/{library.name}")
        library_env = f"LD_LIBRARY_PATH='{device_dir}/lib' "
    strip_count = len(build_dir.parts) - 1
    remote = shlex.quote(f"{device_dir}/{target}")

    def send_test():
        hdc("file", "send", executable, f"{device_dir}/{target}")
        run_device(hdc, f'test "$(stat -c %s {remote})" = {executable.stat().st_size} && chmod 755 {remote}')

    retry_collection(log_path, "推送测试程序", send_test)
    program = (f"GCOV_PREFIX='{device_dir}' GCOV_PREFIX_STRIP={strip_count} {library_env}"
               f"{shlex.quote(f'./{target}')} '--gtest_color=no' '--gtest_filter=*'")
    output, status = run_suite_test(hdc, program, device_dir, log_path)
    with log_path.open("a", encoding="utf-8") as stream:
        print(output, file=stream)
    if not re.search(r"(?m)^\[==========\] Running [1-9]\d* tests?\b", output):
        raise ValueError(f"测试未启动或未匹配到用例，运行日志：{log_path}")
    completed = re.search(r"(?m)^\[==========\] [1-9]\d* tests? from \d+ test (?:suites?|cases?) ran\.", output)
    if status not in (0, 1) or (status == 1 and not completed):
        raise ValueError(f"测试异常结束（退出码：{status}），运行日志：{log_path}")

    command = f"cd '{device_dir}' && tar -cf coverage.tar obj && stat -c %s coverage.tar"
    archive_size = retry_collection(log_path, "打包覆盖率", run_device, hdc, command, timeout=120)
    retry_collection(log_path, "回传覆盖率", receive_coverage, hdc, data_dir, device_dir,
                     expected_size=int(archive_size.rsplit("\n", 1)[-1]))
    write_progress("received")
    return status == 1

# 接收完整后再发布归档，供报告脚本整理。
def receive_coverage(hdc, data_dir, device_dir, expected_size=None):
    data_dir.mkdir(parents=True, exist_ok=True)
    archive = data_dir / "coverage.tar"
    temporary = archive.with_name("coverage.tar.part")
    try:
        hdc("file", "recv", f"{device_dir}/{archive.name}", temporary)
        size = temporary.stat().st_size if temporary.is_file() else 0
        if not size:
            raise ValueError(f"HDC 未收到覆盖率归档：{archive}")
        if expected_size is not None and size != expected_size:
            raise ValueError(f"HDC 收到的覆盖率归档大小不符：{archive}")
        temporary.rename(archive)
    finally:
        temporary.unlink(missing_ok=True)

# 管理单套测试的板端临时目录和采集过程。
def collect_suite(hdc, executable, build_dir, libraries, resources, data_dir, log_path, device_dir):
    directory = shlex.quote(device_dir)
    retry_collection(log_path, "创建板端测试目录", run_device, hdc, f"mkdir -p {directory}")
    try:
        return collect(hdc, executable, build_dir, libraries, resources, data_dir, log_path, device_dir)
    finally:
        try:
            # 已启动且没有退出码时保留目录，避免仍在执行的测试丢失数据。
            run_device(hdc, f"if [ ! -e {directory}/test.log ] || [ -f {directory}/test.exit ]; then rm -rf {directory}; fi")
        except COVERAGE_ERRORS as error:
            write_progress("message", f"警告：无法清理板端临时目录：{error}。")

# 核对服务的 GCOV 配置、信号处理和进程启动时间。
def service_state(hdc, pid):
    environment = run_device(hdc, f"test -r /proc/{pid}/environ && tr '\\000' '\\n' < /proc/{pid}/environ | grep '^GCOV_'")
    values = dict(line.split("=", 1) for line in environment.splitlines() if "=" in line)
    gcov_dir = PurePosixPath(values.get("GCOV_PREFIX", ""))
    if (values.get("GCOV_FETCH_METHOD") != "FM_SIGNA" or not is_within(gcov_dir, "/data/gcov")
            or ".." in gcov_dir.parts):
        raise ValueError("服务没有启用框架的 GCOV 信号采集。")
    status = run_device(hdc, f"cat /proc/{pid}/status")
    caught = re.search(r"(?m)^SigCgt:\s*([0-9a-fA-F]+)", status)
    # 板端的 SIGTTIN 编号为 21，只有服务注册了处理函数才允许发送信号。
    if not caught or not (int(caught[1], 16) & (1 << 20)):
        raise ValueError("服务没有注册 SIGTTIN 处理函数。")
    start_time = run_device(hdc, f"cat /proc/{pid}/stat").rsplit(")", 1)[-1].split()
    if len(start_time) < 20:
        raise ValueError("无法确认服务进程的启动时间。")
    strip = int(values.get("GCOV_PREFIX_STRIP", "0"))
    if strip < 0:
        raise ValueError("服务的 GCOV_PREFIX_STRIP 无效。")
    return gcov_dir, strip, start_time[19]

# 匹配常驻服务并建立采集计划和时间标记。
def prepare_services(hdc, code_dir, build_dir, parts, device_dir):
    plans, skipped = {}, []
    try:
        mapping = read_config(code_dir / "test/testfwk/developer_test/local_coverage/resident_service/system_part_service.json")
        gcda_dirs = mapping.get("component_gcda_dict", {})
        services = {
            name: gcda_dirs[group]
            for group, components in mapping.get("services_component_dict", {}).items()
            if parts.intersection(components) and gcda_dirs.get(group)
            for name in group.split("|")
        }
        if not services:
            return plans, skipped
        processes = defaultdict(set)
        for line in run_device(hdc, "ps -A -o PID,ARGS").splitlines():
            fields = line.strip().split(None, 2)
            if len(fields) < 2 or not fields[0].isdigit():
                continue
            pid, executable = fields[:2]
            process_name = PurePosixPath(executable).name
            processes[process_name].add(pid)
            if process_name == "sa_main" and len(fields) == 3:
                profile = PurePosixPath(fields[2].split()[0])
                if profile.parent == PurePosixPath("/system/profile") and profile.suffix in (".json", ".xml"):
                    processes[profile.stem].add(pid)
    except COVERAGE_ERRORS as error:
        return plans, [f"无法准备服务采集（{error}）"]

    for name, directories in services.items():
        try:
            # 只采集本次构建确实包含插桩产物的部件目录。
            roots = {item for item in directories if item.startswith("obj/") and ".." not in PurePosixPath(item).parts
                     and any((build_dir / item).rglob("*.gcno"))}
            if not roots:
                skipped.append(f"{name}（当前部件没有可配对的插桩产物）")
                continue
            pids = processes.get(name, set())
            if len(pids) != 1:
                raise ValueError("未找到唯一的服务进程。")
            pid = next(iter(pids))
            state = service_state(hdc, pid)
            gcov_dir, strip, _ = state
            root = gcov_dir.joinpath(*build_dir.parts[1 + strip:])
            if pid in plans:
                plans[pid][3].update(roots)
            else:
                plans[pid] = (name, state, root, roots)
        except COVERAGE_ERRORS as error:
            skipped.append(f"{name}（{error}）")
    if plans:
        try:
            run_device(hdc, f"mkdir '{device_dir}' && touch '{device_dir}/start'")
        except COVERAGE_ERRORS as error:
            skipped.append(f"无法创建服务采集标记（{error}）")
            return {}, skipped
    return plans, skipped

# 触发常驻服务写出覆盖率并回收更新的文件。
def collect_services(hdc, plans, device_dir, data_dir, build_dir):
    write_progress("collection_stage", "正在回收常驻服务覆盖率")
    groups = defaultdict(list)
    warnings = []
    collected = []
    try:
        for pid, (name, state, root, directories) in plans.items():
            try:
                if service_state(hdc, pid) != state:
                    raise ValueError("测试期间服务进程或采集配置发生变化。")
                run_device(hdc, f"kill -TTIN {pid}")
                groups[root].append((name, directories))
            except COVERAGE_ERRORS as error:
                warnings.append(f"{name}（{error}）")
        if groups:
            data_dir.mkdir()
        for index, (root, entries) in enumerate(groups.items(), 1):
            stage = f"{device_dir}/{index}"
            try:
                run_device(hdc, f"mkdir '{stage}'")
                directories = sorted({item for _, paths in entries for item in paths})
                find = " ".join(shlex.quote(directory) for directory in directories)
                scan = (f"cd {shlex.quote(root.as_posix())} && "
                        f"find {find} -type f -name '*.gcda' -newer '{device_dir}/start' 2>/dev/null | sort")
                previous = ""
                for _ in range(10):
                    time.sleep(1)
                    output = hdc("shell", scan, timeout=15).strip()
                    if output and output == previous:
                        break
                    previous = output
                files = set()
                for item in output.splitlines():
                    path = PurePosixPath(item)
                    if (path.parts and path.parts[0] == "obj" and ".." not in path.parts and path.suffix == ".gcda"
                            and (build_dir / Path(*path.parts)).with_suffix(".gcno").is_file()):
                        files.add(item)
                if not files:
                    raise ValueError("没有找到本次测试写出且可配对的服务 .gcda。")
                with tempfile.TemporaryDirectory(dir=data_dir) as temporary:
                    listing = Path(temporary) / "files.txt"
                    listing.write_text("\n".join(sorted(files)) + "\n", encoding="utf-8")
                    hdc("file", "send", listing, f"{stage}/files.txt")
                    run_device(hdc, f"cd {shlex.quote(root.as_posix())} && tar -cf '{stage}/coverage.tar' -T '{stage}/files.txt'",
                               timeout=120)
                receive_coverage(hdc, data_dir / str(index), stage)
                for name, paths in entries:
                    if any(is_within(PurePosixPath(file), directory) for file in files for directory in paths):
                        collected.append(name)
                    else:
                        warnings.append(f"{name}（没有找到对应的 .gcda）")
            except COVERAGE_ERRORS as error:
                warnings.extend(f"{name}（{error}）" for name, _ in entries)
    finally:
        try:
            run_device(hdc, f"rm -rf '{device_dir}'")
        except COVERAGE_ERRORS as error:
            warnings.append(f"清理服务采集目录失败（{error}）")
    return collected, warnings

# 从 Ninja 构建图展开部件的板端单测程序。
def expand_part_tests(code_dir, build_dir, part):
    target = f"{part}_test"
    ninja = code_dir / "prebuilts/build-tools/linux-x86/bin/ninja"
    command = [str(ninja), "-C", str(build_dir), "-w", "dupbuild=warn", "-t", "inputs", "-E", target]
    result = subprocess.run(command, capture_output=True, text=True)
    if result.returncode:
        detail = "\n".join(result.stderr.splitlines()[-5:])
        raise ValueError(f"无法展开 {target}：{detail}")
    prefix = f"tests/unittest/{part}/"
    inputs = {path for path in result.stdout.splitlines() if path.startswith(prefix)}

    # 用与产物同名的 Ninja 别名识别测试套，过滤资源文件。
    executables = {}
    with (build_dir / "build.ninja").open(encoding="utf-8") as graph:
        for line in graph:
            if not line.startswith("build "):
                continue
            alias, _, path = line[6:].rstrip("\n").partition(": phony ")
            if path not in inputs:
                continue
            name = Path(path).name
            if alias != name and not alias.endswith(f"$:{name}"):
                continue
            executable = build_dir / path
            if executables.setdefault(name, executable) != executable:
                raise ValueError(f"部件 {part} 的单测产物重名：{name}")
    if not executables:
        raise ValueError(f"{target} 的构建图中没有找到板端单测。")
    return sorted(executables.values())

# 查找指定测试程序并记录所属部件。
def find_tests(code_dir, build_dir, target):
    targets = dict.fromkeys(target.split(","))
    test_root = build_dir / "tests/unittest"
    config = read_config(build_dir / "build_configs/infos_for_testfwk.json")
    part_infos = config.get("phone", {}).get("part_infos", {})
    part_name = {f"{part}_test": part for part in part_infos}.get(",".join(targets))

    if part_name:
        executables = expand_part_tests(code_dir, build_dir, part_name)
    else:
        executables = [path for path in test_root.rglob("*") if path.name in targets and path.is_file()]
        matches = {path.name: path for path in executables}
        if len(matches) != len(executables):
            raise ValueError("单测产物重名，无法区分采集结果。")
        missing = [suite for suite in targets if suite not in matches]
        if missing:
            raise ValueError(f"未找到已编译的测试套：{'、'.join(missing)}")
        executables = [matches[suite] for suite in targets]
    return {executable: executable.relative_to(test_root).parts[0] for executable in executables}

# 逐套采集单测覆盖率并汇总结果。
def collect_tests(hdc, code_dir, build_dir, result_dir, tests, library_index):
    readelf = code_dir / "prebuilts/clang/ohos/linux-x86_64/llvm/bin/llvm-readelf"
    collected, failed_suites, incomplete = [], [], []
    supplied_libraries = {}
    for index, (executable, part) in enumerate(tests.items(), 1):
        name = executable.name
        write_progress("execute", name)
        log_path = result_dir / "logs" / f"{name}.log"
        device_dir = f"/data/local/tmp/tdd-coverage-{result_dir.name}-{index}"
        try:
            libraries = find_coverage_libraries(executable, build_dir, readelf, library_index[part])
            resources = suite_resources(executable, build_dir)
            has_failures = collect_suite(
                hdc, executable, build_dir, libraries, resources, result_dir / "gcda" / name, log_path, device_dir,
            )
        except COVERAGE_ERRORS + (ElementTree.ParseError,) as error:
            incomplete.append(name)
            message = f"错误：覆盖率测试套 {name} 失败：{error}"
            with log_path.open("a", encoding="utf-8") as stream:
                print(f"\n{message}", file=stream)
            write_progress("collection_failed", f"错误：{name} 采集失败，详见 {log_path}")
            continue
        supplied_libraries.update((library.name, destinations) for library, destinations in libraries)
        collected.append(name)
        if has_failures:
            failed_suites.append(name)
            write_progress("message", f"警告：{name} 有用例未通过，覆盖率数据已回收。运行日志：{log_path}")

    if not collected:
        return {}, True
    summary = {
        "测试部件": "、".join(sorted(library_index)),
        "已回收的测试套": "、".join(collected),
        "测试进程的插桩库": "、".join(
            f"{name}（安装记录：{'、'.join(destinations)}）" for name, destinations in sorted(supplied_libraries.items())
        ) or "未提供额外插桩库",
    }
    if failed_suites:
        summary["有失败用例且已回收覆盖率的测试套"] = "、".join(failed_suites)
    if incomplete:
        summary["运行异常或采集失败的测试套"] = "、".join(incomplete)
    return summary, bool(incomplete)

# 写入采集摘要并输出服务提示。
def log_collection_result(summary_path, summary, collected_services, service_warnings):
    service_warnings = [" ".join(message.splitlines()) for message in service_warnings]
    if not summary:
        if service_warnings:
            write_progress("message", f"常驻服务采集提示：{'、'.join(service_warnings)}")
        return

    summary = summary.copy()
    if collected_services:
        summary["已回收的常驻服务"] = "、".join(collected_services)
    if service_warnings:
        summary["常驻服务采集提示"] = "\n  - " + "\n  - ".join(service_warnings)
    summary_path.write_text(
        "".join(f"{label}：{value}\n" for label, value in summary.items()), encoding="utf-8"
    )
    if service_warnings:
        write_progress("message", f"常驻服务有 {len(service_warnings)} 条采集提示，详见 {summary_path}")

# 协调单测与常驻服务采集并返回退出状态。
def main() -> int:
    code_dir, target, result_dir, hdc_path = sys.argv[1:]
    code_dir, result_dir = Path(code_dir), Path(result_dir)
    (result_dir / "gcda").mkdir(exist_ok=True)
    (result_dir / "logs").mkdir(exist_ok=True)
    hdc = partial(run_hdc, Path(hdc_path))

    build_dir = code_dir / "out/rk3568"
    tests = find_tests(code_dir, build_dir, target)
    write_progress("total", len(tests))
    parts = set(tests.values())
    part_paths = read_config(build_dir / "build_configs/parts_info/parts_path_info.json")
    library_index = {part: find_part_libraries(build_dir, part, part_paths.get(part)) for part in parts}

    service_dir = f"/data/local/tmp/tdd-coverage-{result_dir.name}-services"
    plans, service_warnings = prepare_services(hdc, code_dir, build_dir, parts, service_dir)

    summary, failed = collect_tests(hdc, code_dir, build_dir, result_dir, tests, library_index)
    write_progress("collection_stage", "执行结束")

    if summary:
        if plans:
            collected_services, errors = collect_services(hdc, plans, service_dir, result_dir / "gcda" / "services", build_dir)
            service_warnings.extend(errors)
            failed = failed or bool(errors)
        else:
            collected_services = []
    else:
        collected_services = []
        if plans:
            run_device(hdc, f"rm -rf '{service_dir}'")
            failed = True
        else:
            failed = True

    log_collection_result(result_dir / "logs" / "summary.txt", summary, collected_services, service_warnings)
    write_progress("collection_stage", "回收结束")
    return int(failed)

sys.stdout.reconfigure(line_buffering=True)
try:
    raise SystemExit(main())
except COVERAGE_ERRORS as error:
    write_progress("message", f"错误：{error}")
    raise SystemExit(1)
