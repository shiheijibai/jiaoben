"""汇总板端采集和 WSL 覆盖率解析的进度。"""

import json
import sys

# 两个进程向同一临时文件追加完整的进度事件。
def write_progress(event, value=None, stream=None):
    stream = sys.stdout if stream is None else stream
    stream.write(json.dumps((event, value)) + "\n")
    stream.flush()

# 每轮读完新事件后，追加最新进度。
def show_progress(path, finished):
    total = None
    received = parsed = collection_failed = parse_failed = 0
    current_test = current_trace = previous = ""
    with path.open("rb") as stream:
        while True:
            done = finished.is_set()
            while True:
                position = stream.tell()
                line = stream.readline()
                if not line.endswith(b"\n"):
                    stream.seek(position)
                    break
                event, value = json.loads(line)
                if event == "total":
                    total = value
                elif event == "execute":
                    current_test = f"正在执行 {value}"
                elif event == "received":
                    received += 1
                    current_test = ""
                elif event == "collection_stage":
                    current_test = value
                elif event == "parse":
                    current_trace = f"正在解析 {value}"
                elif event == "parse_finished":
                    if value is not None:
                        parsed += int(value)
                        parse_failed += int(not value)
                    current_trace = ""
                elif event in ("collection_failed", "message"):
                    if event == "collection_failed":
                        collection_failed += 1
                        current_test = ""
                    print(value, file=sys.stderr, flush=True)

            draining = current_test == "回收结束" and current_trace
            if total is not None and (done or current_test.startswith("正在") or draining):
                summary = f"已回收 {received}/{total} 套，已解析 {parsed} 套"
                execution = "回收结束" if done else current_test
                parsing = "解析结束" if done else (current_trace or "等待覆盖率数据")
                status = f"{summary} | {execution} | {parsing}"
                if status != previous:
                    print(status, flush=True)
                    previous = status

            if done:
                if total is not None:
                    print(f"共 {total} 套，回收 {received} 套，采集失败 {collection_failed} 套。"
                          f"已回收的测试套中，解析成功 {parsed} 套，失败 {parse_failed} 套。", flush=True)
                return

            finished.wait(0.25)
