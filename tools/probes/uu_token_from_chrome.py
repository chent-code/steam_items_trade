#!/usr/bin/env python3
"""从本机 Chrome cookie 库提取 UUYP 网页登录 token(uu_token),校验后写入 data/config.json。

背景:
  UUYP 网页(https://www.youpin898.com/)登录成功后把 JWT 写入 cookie uu_token,
  有效期约 10 天(JWT exp),没有 refresh 接口;到期后需要重新网页登录。
  watcher 每轮会自动调用同样的导入逻辑,本脚本用于手动立即导入/检查。

用法:
  python3 tools/probes/uu_token_from_chrome.py                    # 提取并写入 config
  python3 tools/probes/uu_token_from_chrome.py --no-write         # 只检查,不写入
  python3 tools/probes/uu_token_from_chrome.py --profile ~/.config/google-chrome/Profile 1

依赖: cryptography、dbus(Linux keyring);与 steam_cookie_from_chrome.py 相同。
"""
import argparse
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "core"))
import uu_auth  # noqa: E402
from paths import CONFIG_FILE  # noqa: E402


def load_cfg():
    if os.path.exists(CONFIG_FILE):
        with open(CONFIG_FILE, encoding="utf-8") as f:
            return json.load(f)
    return {}


def save_cfg(cfg):
    tmp = CONFIG_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
        f.write("\n")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, CONFIG_FILE)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--profile", default=None,
                    help="Chrome profile 目录(默认 ~/.config/google-chrome/Default,"
                         "或 config 的 uu_chrome_profile)")
    ap.add_argument("--no-write", action="store_true", help="只检查,不写 config.json")
    args = ap.parse_args()

    cfg = load_cfg()
    profile = args.profile or cfg.get("uu_chrome_profile") or None
    cur = cfg.get("uu_token") or ""
    print(f"config 当前 token 过期: {uu_auth.token_exp_text(cur)}")
    tok = uu_auth.read_chrome_uu_token(profile)
    if not tok:
        print("未在 Chrome cookie 库中找到 uu_token。")
        print("请先用 Chrome 登录 https://www.youpin898.com/ ;"
              "如登录在非默认 profile,请用 --profile 指定目录。")
        return 1
    print(f"Chrome token 过期      : {uu_auth.token_exp_text(tok)}")
    if tok == cur:
        print("与 config 中 token 一致,无需更新。")
        return 0
    ok, err = uu_auth.validate_token(tok, cfg.get("uu_device_token", ""))
    if not ok:
        print(f"校验失败: {err}")
        return 1
    if args.no_write:
        print("校验成功(--no-write: 未写入 config.json)")
        return 0
    cfg["uu_token"] = tok
    save_cfg(cfg)
    print(f"已写入 {CONFIG_FILE}(token 未打印)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
