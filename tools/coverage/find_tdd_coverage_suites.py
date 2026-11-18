"""优先从覆盖率索引查找测试套，缺少记录时按 Ninja 单测规则筛选。"""

import json
import os
import re
import sys
from collections import defaultdict
from functools import lru_cache
from pathlib import Path

SUITE_INDEX_DIR = Path(__file__).parent / "suite-index"
COVERAGE_ERRORS = (OSError, ValueError)
UNITTEST_OUTPUT = re.compile(r"([^/\s]+)/(?:[^/\s]+/)*([A-Za-z0-9_][A-Za-z0-9_.-]*)")
HEADER_SUFFIXES = {".h", ".hh", ".hpp", ".hxx"}
CPP_SUFFIXES = {".c", ".cc", ".cpp", ".cxx"}
SOURCE_SUFFIXES = HEADER_SUFFIXES | CPP_SUFFIXES
INCLUDE = re.compile(r'^[ \t]*#[ \t]*include[ \t]*[<"]([^">]+)[">]', re.MULTILINE)
COMPILE_SOURCE = re.compile(r"^(?:cc|cxx) ((?:\$.|[^\s])+)")
EXCLUDED_DIRECTORIES = {"test", "tests", "unittest", "moduletest", "systemtest", ".git", "out", "prebuilts"}

# 统一源码和测试套名称的匹配格式。
def normalize_name(name):
    name = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name)
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")

# 从构建图读取可构建的测试套及所属部件。
def read_suites(build_dir):
    suites = {}
    with (build_dir / "build.ninja").open(encoding="utf-8", errors="replace") as graph:
        for line in graph:
            if not line.startswith("build "):
                continue
            name, separator, output = line[6:].partition(": phony tests/unittest/")
            if not separator:
                continue
            match = UNITTEST_OUTPUT.fullmatch(output.strip())
            if match and match[2] == name.rsplit("$:", 1)[-1]:
                part, suite = match.groups()
                suites[suite] = part
    return suites

# 从工具链构建图找到每个测试套的规则目录。
def read_suite_rules(build_dir, suites):
    rules = defaultdict(set)
    prefix = "subninja obj/"
    with (build_dir / "toolchain.ninja").open(encoding="utf-8", errors="replace") as graph:
        for line in graph:
            if not line.startswith(prefix):
                continue
            directory, _, filename = line[len(prefix):].strip().rpartition("/")
            suite, suffix = os.path.splitext(filename)
            if suffix == ".ninja" and suite in suites:
                rules[suite].add(Path(directory))
    return rules

# 缓存同一测试目录的直接头文件引用。
@lru_cache(maxsize=None)
def read_test_includes(directory):
    if not directory.is_dir():
        return {}
    return {
        path: INCLUDE.findall(path.read_text(encoding="utf-8", errors="replace"))
        for path in directory.iterdir() if path.suffix in CPP_SUFFIXES and path.is_file()
    }

# 找到测试目录中直接引用目标头文件的源码。
def find_header_users(test_dir, build_dir, headers):
    sources = set()
    for path, includes in read_test_includes(test_dir).items():
        for include in includes:
            matches = headers.get(include.rsplit("/", 1)[-1], ())
            if any(header.as_posix().endswith("/" + include) or os.path.normpath(test_dir / include) == str(header)
                   for header in matches):
                sources.add(os.path.relpath(path, build_dir))
                break
    return sources

# 确认 Ninja 规则直接编译了指定源码。
def compiles_source(build_dir, name, directory, sources):
    if not sources:
        return False
    rule = build_dir / "obj" / directory / f"{name}.ninja"
    with rule.open(encoding="utf-8", errors="replace") as stream:
        for line in stream:
            if line.startswith("build ") and (match := COMPILE_SOURCE.match(line.partition(": ")[2])):
                source = match[1].replace("$ ", " ").replace("$:", ":").replace("$$", "$")
                if os.path.normpath(source) in sources:
                    return True
    return False

# 同目录没有头文件时，查找源码直接引用的相邻 include 头文件。
def source_headers(source):
    headers = [source.with_suffix(suffix) for suffix in HEADER_SUFFIXES]
    headers = [header for header in headers if header.is_file()]
    include_dir = source.parent.parent / "include"
    if headers or source.suffix not in CPP_SUFFIXES or not include_dir.is_dir():
        return headers

    for include in INCLUDE.findall(source.read_text(encoding="utf-8", errors="replace")):
        header = include_dir / Path(include).name
        if (header.stem == source.stem and header.suffix in HEADER_SUFFIXES and header.is_file()
                and (header.as_posix().endswith("/" + include)
                     or os.path.normpath(source.parent / include) == str(header))):
            headers.append(header)
    return headers

# 按测试套名称、目录和头文件引用筛选相关测试套。
def find_suites(code_dir, build_dir, source, suites, rules):
    relative = source.relative_to(code_dir)
    files = [source]
    if source.is_dir():
        files = []
        for directory, subdirs, names in os.walk(source):
            subdirs[:] = sorted(set(subdirs) - EXCLUDED_DIRECTORIES)
            files.extend(Path(directory) / name for name in sorted(names) if Path(name).suffix in SOURCE_SUFFIXES)
        if not files:
            raise ValueError(f"目录中没有可查找的 C/C++ 源码：{relative}")

    # 优先检查同部件的测试套名称和测试目录。
    candidates = [name for name in rules if suites[name] in relative.parts] or list(rules)
    stems = set()
    components = set()
    for file in files:
        stem = normalize_name(file.stem)
        component = normalize_name(file.parent.name)
        stems.add(stem)
        if component and (stem == component or stem.startswith(component + "_")):
            components.add(component)

    selected = set()
    for name in candidates:
        words = normalize_name(name).split("_")
        if any("_".join(words[:end]) in stems for end in range(1, len(words) + 1)):
            selected.add(name)
        elif any(normalize_name(directory.name) in components for directory in rules[name]):
            selected.add(name)

    # 检查测试源码直接包含的头文件，补上跨组件测试。
    headers = defaultdict(set)
    for file in files:
        if file.suffix in HEADER_SUFFIXES:
            headers[file.name].add(file)
        elif file == source and source.is_file():
            for header in source_headers(source):
                headers[header.name].add(header)
    if headers:
        remaining = [name for name in candidates if name not in selected]
        directories = {directory for name in remaining for directory in rules[name]}
        header_users = {directory: find_header_users(code_dir / directory, build_dir, headers) for directory in directories}
        for name in remaining:
            if any(compiles_source(build_dir, name, directory, header_users[directory]) for directory in rules[name]):
                selected.add(name)

    # 单个源文件只有一个直接编译目标时，用该目标兜底。
    if not selected and source.is_file() and source.suffix in CPP_SUFFIXES:
        sources = {os.path.relpath(source, build_dir)}
        direct = {name for name in candidates
                  if any(compiles_source(build_dir, name, directory, sources) for directory in rules[name])}
        if len(direct) == 1:
            selected = direct
    if not selected:
        raise ValueError(f"未找到与 {relative} 对应的测试套，可用 -cover suite <测试套> 指定。")
    return selected

# 一次读取工程内的覆盖率索引。
def read_suite_indexes():
    records = []
    for path in SUITE_INDEX_DIR.glob("*.json"):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(record, dict):
                raise ValueError("记录应为源码到测试套的映射")
        except COVERAGE_ERRORS as error:
            print(f"警告：无法读取覆盖率记录 {path}：{error}", file=sys.stderr)
            continue
        records.append(record)
    return records

# 从索引查找当前文件或目录对应的测试套。
def recorded_suites(source, relative, suites, records):
    matches = set()
    if source.is_dir():
        prefix = "" if relative == "." else relative + "/"
        for record in records:
            for file, names in record.items():
                if file.startswith(prefix):
                    matches.update(names)
    else:
        for record in records:
            matches.update(record.get(relative, ()))
    return {name for name in matches if name in suites}

# 优先读取索引，按需加载 Ninja 规则并输出测试套列表。
def main() -> int:
    code_dir, *source_paths = sys.argv[1:]
    code_dir = Path(code_dir)
    build_dir = code_dir / "out/rk3568"
    suites = read_suites(build_dir)
    records = read_suite_indexes()
    rules = read_suite_rules(build_dir, suites)
    selected = set()

    for source in map(Path, source_paths):
        relative = source.relative_to(code_dir).as_posix()
        recorded = recorded_suites(source, relative, suites, records)
        if recorded:
            print(f"使用覆盖率索引：{relative}", file=sys.stderr)
            selected.update(recorded)
        else:
            print(f"按 Ninja 规则、名称和头文件查找：{relative}", file=sys.stderr)
            selected.update(find_suites(code_dir, build_dir, source, suites, rules))
    print(",".join(sorted(selected)))
    return 0

sys.stdout.reconfigure(line_buffering=True)
try:
    raise SystemExit(main())
except COVERAGE_ERRORS as error:
    print(f"错误：{error}", file=sys.stderr)
    raise SystemExit(1)
