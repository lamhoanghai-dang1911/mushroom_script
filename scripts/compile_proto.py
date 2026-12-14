"""Compile proto/capture.proto into app/grpc/generated/ Python gRPC stubs."""

from __future__ import annotations

import re
import sys
from pathlib import Path

from grpc_tools import protoc

PROJECT_ROOT = Path(__file__).resolve().parent.parent
PROTO_DIR = PROJECT_ROOT / "proto"
OUT_DIR = PROJECT_ROOT / "app" / "grpc" / "generated"


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    init_file = OUT_DIR / "__init__.py"
    if not init_file.exists():
        init_file.write_text(
            '"""Generated gRPC stubs compiled from proto/capture.proto."""\n',
            encoding="utf-8",
        )

    proto_file = PROTO_DIR / "capture.proto"
    args = [
        "grpc_tools.protoc",
        f"-I{PROTO_DIR}",
        f"--python_out={OUT_DIR}",
        f"--grpc_python_out={OUT_DIR}",
        str(proto_file),
    ]
    exit_code = protoc.main(args)
    if exit_code != 0:
        sys.exit(exit_code)

    grpc_stub = OUT_DIR / "capture_pb2_grpc.py"
    text = grpc_stub.read_text(encoding="utf-8")
    patched = re.sub(
        r"^import capture_pb2 as capture__pb2$",
        "from . import capture_pb2 as capture__pb2",
        text,
        flags=re.MULTILINE,
    )
    grpc_stub.write_text(patched, encoding="utf-8")
    print(f"Compiled {proto_file.name} -> {OUT_DIR}")


if __name__ == "__main__":
    main()
