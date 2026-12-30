"""Provision a new settings login from a terminal, without accepting a password argument."""
import argparse
from getpass import getpass
import sys

from app.ai.settings_auth import initialize
from app.core.settings import load_settings


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--origin", required=True, help="HTTPS origin of the existing dashboard, without a path")
    args = parser.parse_args()
    if not sys.stdin.isatty():
        parser.error("터미널에서 실행하세요.")
    root = load_settings().storage_dir / "ai-xrp"
    password = getpass("초기 비밀번호: ")
    if getpass("비밀번호 확인: ") != password:
        parser.error("비밀번호가 일치하지 않습니다.")
    try:
        initialize(root, password, args.origin.rstrip("/"))
    except FileExistsError:
        parser.error("이미 초기화되었습니다. 설정 화면에서 변경하세요.")
    except ValueError as exc:
        parser.error(str(exc))
    print("설정 비밀번호 초기화 완료")


if __name__ == "__main__":
    main()
