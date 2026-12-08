"""
スキン PNG を MineSkin で署名付きテクスチャにして、/give コマンド（Java 1.21.5 以降）を出力します。
回数の上限に当たったときは、自動で待ってから再試行します。

  python png2head.py head.png            # 1回だけ変換
  python png2head.py head.png --watch    # 保存するたびに自動で変換

pyperclip が入っていれば、コマンドをクリップボードにもコピーします。
"""
import os
import sys
import time

import mineskin

try:
    import pyperclip
except ImportError:
    pyperclip = None


def command(value: str) -> str:
    return '/give @s minecraft:player_head[profile={properties:[{name:"textures",value:"' + value + '"}]}]'


def status(state, info):
    if state == "waiting":
        why = {"limit": "回数の上限", "server": "MineSkin の一時的なエラー", "pace": "間隔調整"}.get(info.get("reason"), "待機")
        print(f"  {why}のため {info['seconds']:.0f} 秒待ちます…")
    else:
        print("  MineSkin に送信中…")


def run_once(path: str):
    print(f"{path} を変換します")
    with open(path, "rb") as f:
        png = f.read()
    cmd = command(mineskin.generate(png, on_status=status))
    print(cmd)
    if pyperclip:
        pyperclip.copy(cmd)
        print("→ クリップボードにコピーしました")


def main():
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(1)
    path = sys.argv[1]
    if "--watch" not in sys.argv:
        run_once(path)
        return
    print(f"{path} の保存を監視中（Ctrl+C で終了）")
    last = None
    while True:
        try:
            m = os.path.getmtime(path)
            if m != last:
                if last is not None:
                    time.sleep(0.5)  # 書き込み完了を待つ
                    run_once(path)
                last = m
        except FileNotFoundError:
            pass
        except Exception as e:
            print(f"エラー: {e}")
        time.sleep(1)


if __name__ == "__main__":
    main()
