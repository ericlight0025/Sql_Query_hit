# -*- coding: utf-8 -*-
"""
設定檔（config.toml）與命令列參數的測試。

檢查項目：
- 範例 config.toml 可以正確讀取，Windows 路徑（單引號）反斜線保留原樣
- 雙引號 Windows 路徑會顯示易懂的錯誤提示
- UTF-8 BOM、CP950 編碼的設定檔都能讀
- 優先順序：命令列 > 設定檔 > 預設值
- 舊版 --folders / --fields 與 open_report 已移除：會被拒絕／警告
- 欄位清理（空白、BOM、重複、大小寫）、副檔名正規化、output_dir 自動建立
- 預設只產生 result.txt；html = true 或 --html 才產生 report.html
- 型別錯誤、缺少欄位／資料夾時給出明確錯誤

用法：python test/test_config.py
"""
import contextlib
import importlib.util
import io
import os
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
spec = importlib.util.spec_from_file_location("finder", ROOT / "sql_coverage_finder.py")
finder = importlib.util.module_from_spec(spec)
spec.loader.exec_module(finder)

failures = []


def check(cond, msg):
    print(("  OK  " if cond else "  NG  ") + msg)
    if not cond:
        failures.append(msg)


def settings_for(*argv):
    return finder.resolve_settings(finder.parse_args(list(argv)))


def config_error(*argv):
    try:
        settings_for(*argv)
    except finder.ConfigError as exc:
        return str(exc)
    return ""


with tempfile.TemporaryDirectory() as tmp:
    tmp = Path(tmp)
    old_cwd = os.getcwd()
    os.chdir(tmp)
    try:
        # 1. 範例 config.toml
        s = settings_for("--config", str(ROOT / "config.toml"))
        check(s["folders"] == [r"U:\Project\SQL", r"U:\Batch\SQL", r"D:\Work\SQL"], "範例 config.toml：Windows 路徑（單引號）反斜線保留原樣")
        check(len(s["fields"]) == 10 and "交易序號" in s["fields"] and "ACCOUNT_NO" in s["fields"], "範例 config.toml：讀到 10 個中英文欄位")
        check(s["max_files"] == 5 and s["top"] == 5 and s["suffixes"] == {".sql", ".txt"}, "範例 config.toml：max_files、top、extensions")
        check(s["html"] is False and s["open_report"] is False, "範例 config.toml：html = false（預設只產生 result.txt），不開啟報告")

        # 2. 雙引號 Windows 路徑 → 友善提示
        bad = tmp / "bad.toml"
        bad.write_text('folders = ["U:\\Project\\SQL"]\nfields = ["A"]\n', encoding="utf-8")
        msg = config_error("--config", str(bad))
        check("單引號" in msg, "雙引號 Windows 路徑：錯誤訊息提示改用單引號")

        # 3. BOM 與 CP950 編碼、欄位清理
        cfg = tmp / "bom.toml"
        cfg.write_text("folders = ['D:\\資料']\nfields = ['  交易序號 ', '交易序號', 'account_no', 'ACCOUNT_NO', '\u200b幣別']\n",
                       encoding="utf-8-sig")
        s = settings_for("--config", str(cfg))
        check(s["fields"] == ["交易序號", "account_no", "幣別"], f"UTF-8 BOM 設定檔：欄位去空白、去零寬、去重 → {s['fields']}")
        cfg950 = tmp / "cp950.toml"
        cfg950.write_bytes("folders = ['D:\\資料']\nfields = ['分行代號', '交易金額']\n".encode("cp950"))
        s = settings_for("--config", str(cfg950))
        check(s["fields"] == ["分行代號", "交易金額"] and s["folders"] == ["D:\\資料"], "CP950 編碼的設定檔可以讀取")

        # 4. 優先順序：命令列 > 設定檔 > 預設值
        cfg2 = tmp / "prio.toml"
        cfg2.write_text("folders = ['X']\nfields = ['A']\nmax_files = 3\ntop = 7\nextensions = ['sql', '.TXT', '.Bak']\n"
                        "output_dir = 'out'\nhtml = true\n", encoding="utf-8")
        s = settings_for("--config", str(cfg2))
        check(s["max_files"] == 3 and s["top"] == 7, "設定檔的 max_files、top 生效")
        check(s["suffixes"] == {".sql", ".txt", ".bak"}, "extensions 自動補點、轉小寫")
        check(s["output_dir"] == Path("out") and s["html"] is True and s["open_report"] is False, "設定檔的 output_dir、html 生效；沒加 --open 不開啟報告")
        s = settings_for("--config", str(cfg2), "--max-files", "4", "--top", "2", "--output-dir", "o2", "--open")
        check(s["max_files"] == 4 and s["top"] == 2 and s["output_dir"] == Path("o2") and s["open_report"] is True,
              "命令列參數覆蓋設定檔")
        s = settings_for("--config", str(cfg2), "--no-html", "--open")
        check(s["html"] is False and s["open_report"] is False, "--no-html 覆蓋 html = true，此時 --open 不作用")
        cfg3 = tmp / "min.toml"
        cfg3.write_text("folders = ['X']\nfields = ['A']\n", encoding="utf-8")
        s = settings_for("--config", str(cfg3))
        check(s["max_files"] == 5 and s["top"] == 5 and s["html"] is False and s["open_report"] is False
              and s["output_dir"] == Path("."), "設定檔沒寫的項目使用預設值（5、5、只產生 txt、不開啟、目前資料夾）")
        s = settings_for("--config", str(cfg3), "--html")
        check(s["html"] is True and s["open_report"] is False, "--html 覆蓋預設值，沒加 --open 不開啟報告")

        # 5. 已移除的參數、自動讀取 config.toml
        for removed in (["--folders", "f.txt"], ["--fields", "f.txt"], ["--no-open"]):
            with contextlib.redirect_stderr(io.StringIO()):
                try:
                    finder.parse_args(removed)
                    rejected = False
                except SystemExit:
                    rejected = True
            check(rejected, f"已移除的命令列參數 {removed[0]} 會被拒絕")
        (tmp / "config.toml").write_text("folders = ['AUTO']\nfields = ['B']\n", encoding="utf-8")
        s = settings_for()
        check(s["folders"] == ["AUTO"], "未指定 --config 時自動讀取目前資料夾的 config.toml")

        # 6. 錯誤處理
        (tmp / "config.toml").unlink()
        check("找不到設定檔" in config_error("--config", "nope.toml"), "指定的設定檔不存在：明確錯誤")
        check("沒有指定資料夾" in config_error(), "沒有設定檔也沒有參數：提示資料夾")
        e = tmp / "e1.toml"
        e.write_text("folders = ['X']\nfields = []\n", encoding="utf-8")
        check("需求欄位為空" in config_error("--config", str(e)), "fields 為空：明確錯誤")
        e.write_text("folders = ['X']\nfields = ['A']\nmax_files = 0\n", encoding="utf-8")
        check("max_files" in config_error("--config", str(e)), "max_files = 0：明確錯誤")
        e.write_text("folders = ['X']\nfields = ['A']\ntop = '5'\n", encoding="utf-8")
        check("top" in config_error("--config", str(e)), "top 為字串：明確錯誤")
        e.write_text("folders = 'X'\nfields = [1, 2]\n", encoding="utf-8")
        check("fields" in config_error("--config", str(e)), "fields 不是字串清單：明確錯誤")
        e.write_text("folders = ['X']\nfields = ['A']\nopen_report = true\n", encoding="utf-8")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            s = settings_for("--config", str(e), "--html")
        check("open_report" in err.getvalue() and s["open_report"] is False, "已移除的 open_report：顯示忽略警告且不作用")
        e.write_text("folders = ['X']\nfields = ['A']\nhtml = 1\n", encoding="utf-8")
        check("html" in config_error("--config", str(e)), "html 不是布林值：明確錯誤")
        e.write_text("folders = ['X']\nfields = ['A']\nfeilds = ['typo']\n", encoding="utf-8")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            settings_for("--config", str(e))
        check("feilds" in err.getvalue(), "拼錯的設定項目會顯示警告")
        check("≥ 1" in config_error("--config", str(cfg3), "--top", "0"), "--top 0：明確錯誤")

        # 7. 端對端：設定檔 → 搜尋 → 輸出到 output_dir
        data = tmp / "sql"
        data.mkdir()
        (data / "a.sql").write_text("SELECT t.acct AS 帳號, t.amt AS TXN_AMT FROM x t", encoding="utf-8")
        (data / "b.SQL").write_text("SELECT 交易序號 FROM y", encoding="cp950")
        (data / "c.bak").write_text("SELECT 幣別 FROM z", encoding="utf-8")
        run = tmp / "run.toml"
        run.write_text(f"folders = ['{data}']\nfields = ['帳號', 'TXN_AMT', '交易序號', '幣別']\noutput_dir = 'reports/today'\n",
                       encoding="utf-8")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = finder.main(["--config", str(run)])
        text = out.getvalue()
        check(rc == 0, "端對端：執行成功")
        check((tmp / "reports/today/result.txt").is_file() and not (tmp / "reports/today/report.html").exists(),
              "端對端：預設只寫 result.txt，output_dir 自動建立，不產生 report.html")
        check("HTML 報告" not in text, "端對端：預設不顯示 HTML 報告路徑")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            finder.main(["--config", str(run), "--html"])
        check((tmp / "reports/today/report.html").is_file() and "HTML 報告" in out.getvalue(), "端對端：--html 產生 report.html")
        run.write_text(run.read_text(encoding="utf-8") + "html = true\n", encoding="utf-8")
        (tmp / "reports/today/report.html").unlink()
        with contextlib.redirect_stdout(io.StringIO()):
            finder.main(["--config", str(run)])
        check((tmp / "reports/today/report.html").is_file(), "端對端：設定檔 html = true 產生 report.html")
        check("75% (3/4)" in text and "缺少欄位   : 1（幣別）" in text, "端對端：.bak 不掃描，覆蓋 3/4、缺少 幣別")
        run.write_text(f"folders = ['{data}']\nfields = ['幣別']\nextensions = ['.bak']\n", encoding="utf-8")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            finder.main(["--config", str(run), "--output-dir", str(tmp / "o3")])
        check("100% (1/1)" in out.getvalue(), "端對端：extensions 改成 .bak 後可掃描 .bak 檔")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = finder.main(["--config", str(tmp / "nope.toml")])
        check(rc == 2 and "找不到設定檔" in err.getvalue(), "端對端：設定錯誤時 exit code 2 並顯示原因")
        # 8. 編碼：沒有 BOM 的 UTF-16、含 NUL 的二進位檔
        sql = "SELECT a.c1 AS 交易序號, ACCOUNT_NO FROM t a"
        text, enc = finder.decode_bytes(sql.encode("utf-16-le"))
        check(text == sql and enc == "utf-16-le", "無 BOM 的 UTF-16 LE 能正確解碼")
        text, enc = finder.decode_bytes(sql.encode("utf-16-be"))
        check(text == sql and enc == "utf-16-be", "無 BOM 的 UTF-16 BE 能正確解碼")
        try:
            finder.decode_bytes(b"SELECT\x00\x00\x00 x")
            check(False, "含 NUL 的二進位檔應列為讀取失敗")
        except UnicodeDecodeError:
            check(True, "含 NUL 的二進位檔列為讀取失敗（不當成 0 命中）")

        # 9. 副檔名寫成 *.sql 也可以
        star = tmp / "star.toml"
        star.write_text("folders = ['x']\nfields = ['A']\nextensions = ['*.SQL', 'txt']\n", encoding="utf-8")
        check(settings_for("--config", str(star))["suffixes"] == {".sql", ".txt"}, "副檔名 *.SQL、txt 正規化為 .sql、.txt")

        # 10. HTML 覆蓋率與文字報告一致（2/3 顯示 66%，不是四捨五入的 67%）
        groups = {0b011: ["/a.sql"]}
        res = finder.search_best_combos(groups, 5, 5)
        page = finder.build_html(["A", "B", "C"], 1, {"/a.sql": 3}, groups, [], [], res, 5, 5, 0.1, ["/"])
        check(">66%</text>" in page, "HTML 圓環覆蓋率與文字報告一致（66%）")

        # 11. 互動式設定選單（--setup）：用模擬輸入建立設定檔，再讀回來
        check(finder.toml_str(r"U:\Project\SQL") == r"'U:\Project\SQL'", "設定選單：Windows 路徑寫成單引號")
        weird = ["it's", 'a"b\\c', "帳號"]
        check(finder.tomllib.loads("x = " + finder.toml_list(weird))["x"] == weird, "設定選單：含引號的字串寫出後可讀回")
        menu_cfg = tmp / "menu.toml"
        keys = "\n".join([
            "1", "a", str(data), "D:\\不存在\\SQL", "", "d 2", "",      # 資料夾：新增兩個、刪掉不存在的
            "2", "a", "帳號, TXN_AMT、交易序號", "帳號", "幣別", "", "",  # 欄位：一行多個、重複略過
            "3", "4", "4", "abc", "3", "5", "sql *.txt", "7",          # max_files=4、top=3、副檔名、html 切換
            "s", "q", "",
        ])
        import builtins
        feed = iter(keys.split("\n"))
        real_input = builtins.input
        builtins.input = lambda prompt="": next(feed)
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                rc = finder.main(["--setup", "--config", str(menu_cfg)])
        finally:
            builtins.input = real_input
        saved = finder.load_config(menu_cfg)
        check(rc == 0 and saved["folders"] == [str(data)], "設定選單：資料夾新增／刪除後存檔")
        check(saved["fields"] == ["帳號", "TXN_AMT", "交易序號", "幣別"], "設定選單：欄位一行多個、重複略過")
        check(saved["max_files"] == 4 and saved["top"] == 3 and saved["extensions"] == [".sql", ".txt"] and saved["html"] is True,
              "設定選單：max_files、top、副檔名、html 正確存檔")
        # 「存檔並執行」：直接跑搜尋
        feed = iter(["7", "r"])
        builtins.input = lambda prompt="": next(feed)
        out = io.StringIO()
        try:
            with contextlib.redirect_stdout(out):
                rc = finder.main(["--setup", "--config", str(menu_cfg), "--output-dir", str(tmp / "o4")])
        finally:
            builtins.input = real_input
        check(rc == 0 and "75% (3/4)" in out.getvalue() and (tmp / "o4/result.txt").is_file(), "設定選單：存檔並執行搜尋")
        # 12. 全螢幕設定介面（TUI）：以模擬按鍵驅動
        check(finder.fit_tail("/very/long/path/to/file.sql", 12) == "…to/file.sql" and finder.display_width(finder.fit_head("交易序號交易序號", 7)) <= 7,
              "TUI：路徑保留結尾、中文依顯示寬度截斷")

        def drive(keys, cfg_path):
            seq = iter(keys)
            real_key, real_term = finder.read_key, finder._TuiTerminal

            class NoTerm:
                def __enter__(self): return self
                def __exit__(self, *a): return False
            finder.read_key = lambda: next(seq)
            finder._TuiTerminal = NoTerm
            try:
                with contextlib.redirect_stdout(io.StringIO()):
                    return finder.setup_tui(cfg_path)
            finally:
                finder.read_key, finder._TuiTerminal = real_key, real_term

        tui_cfg = tmp / "tui.toml"
        chars = lambda t: list(t)
        keys = (["1", "a"] + chars(str(data)) + ["enter"] + chars("D:\\Work\\SQL") + ["enter", "esc",   # 資料夾新增兩個
                 "down", "d", "u", "d", "esc",                                                          # 刪除、復原、再刪除
                 "2", "a"] + chars("帳號,TXN_AMT、交易序號") + ["enter"] + chars("帳號") + ["enter", "esc", "esc",  # 欄位（重複略過）
                 "down", "right", "right", "left",                                                      # max_files 5→6→7→6
                 "4"] + ["backspace"] + chars("3") + ["enter",                                           # top 改成 3
                 "5"] + ["backspace"] * 10 + chars("SQL txt") + ["enter",                                # 副檔名
                 "7", "s", "q"])
        result = drive(keys, tui_cfg)
        saved = finder.load_config(tui_cfg)
        check(result is False and saved["folders"] == ["D:\\Work\\SQL"], "TUI：新增、刪除、復原資料夾後存檔")
        check(saved["fields"] == ["帳號", "TXN_AMT", "交易序號"], "TUI：欄位一行多個、重複略過")
        check(saved["max_files"] == 6 and saved["top"] == 3 and saved["extensions"] == [".sql", ".txt"] and saved["html"] is True,
              "TUI：左右鍵調整數字、輸入數字與副檔名、Enter 切換 HTML")
        check(drive(["r", "q"], tmp / "empty_tui.toml") is False, "TUI：沒有資料夾／欄位時 r 被擋下，不會執行")
        check(drive(["r"], tui_cfg) is True, "TUI：設定完整時 r 存檔並回傳要執行搜尋")
        check(drive(["down", "down", "right", "q", "q"], tui_cfg) is False, "TUI：有未存檔修改時，第一次 q 要求確認，第二次才離開")
        check(finder.load_config(tui_cfg)["max_files"] == 6, "TUI：未存檔離開不會改動設定檔")
        # 13. TUI 資料夾瀏覽器：用方向鍵逛資料夾、空白鍵加入
        brow = tmp / "brow"
        for name in ("alpha", "beta", "gamma"):
            (brow / name / "sub").mkdir(parents=True)
        brow_cfg = tmp / "brow.toml"
        brow_cfg.write_text(f"folders = ['{brow}']\nfields = ['A']\n", encoding="utf-8")
        # 從現有資料夾 brow 開始：下移到 alpha 加入 → 進入 beta → 空白鍵加入 beta/sub → 上一層 → 回到 gamma 加入 → 重複加入不會重複
        keys = ["1", "b", "down", " ", "down", "enter", "down", " ", "backspace", "down", " ", " ", "esc", "esc", "s", "q"]
        drive(keys, brow_cfg)
        got = finder.load_config(brow_cfg)["folders"]
        expect = [str(brow), str(brow / "alpha"), str(brow / "beta" / "sub"), str(brow / "gamma")]
        check(got == expect, f"TUI 瀏覽器：用方向鍵進入、返回並加入資料夾，重複加入不會重複（{len(got)} 個）")
        keys = ["1", "b", "enter", "esc", "q", "q"]  # 選「..」Enter 會往上一層，不應改變清單
        drive(keys, brow_cfg)
        check(finder.load_config(brow_cfg)["folders"] == expect, "TUI 瀏覽器：往上一層、離開不會改動清單")
        # 14. 安全性：異常檔名、具名管道、大檔、top 上限、搜尋時間上限、原子存檔、HTML CSP
        check(finder.safe_text("a\x1b[31mb\nc\ud800d\x9be") == "a?[31mb?c�d?e", "安全：控制字元、ESC、C1、孤立代理字元都被替換")
        weird = tmp / "weird"
        weird.mkdir()
        (weird / "esc\x1b[2Jname.sql").write_text("SELECT 帳號 FROM t", encoding="utf-8")
        (weird / "new\nline.sql").write_text("SELECT 交易序號 FROM t", encoding="utf-8")
        if os.name != "nt":
            with open(os.path.join(os.fsencode(weird), b"bad\xff\xfe.sql"), "wb") as fh:
                fh.write("SELECT 幣別 FROM t".encode("utf-8"))
            os.mkfifo(weird / "pipe.sql")
        big = weird / "big.sql"
        big.write_text("SELECT 帳號 FROM t " + "x" * 5000, encoding="utf-8")
        wcfg = tmp / "weird.toml"
        wcfg.write_text(f"folders = ['{weird}']\nfields = ['帳號', '交易序號', '幣別']\nhtml = true\noutput_dir = '{tmp / 'wout'}'\n", encoding="utf-8")
        real_limit = finder.MAX_FILE_BYTES
        finder.MAX_FILE_BYTES = 1000
        import signal
        if hasattr(signal, "alarm"):
            signal.alarm(20)  # 具名管道若讓程式卡住，20 秒後中止測試
        out, err = io.StringIO(), io.StringIO()
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = finder.main(["--config", str(wcfg)])
        finally:
            finder.MAX_FILE_BYTES = real_limit
            if hasattr(signal, "alarm"):
                signal.alarm(0)
        text = out.getvalue()
        result_txt = (tmp / "wout" / "result.txt").read_text(encoding="utf-8-sig")
        html_txt = (tmp / "wout" / "report.html").read_text(encoding="utf-8")
        check(rc == 0 and "\x1b" not in text and "\x1b" not in result_txt and "\x1b" not in html_txt,
              "安全：檔名中的 ESC 序列不會輸出到終端機、result.txt、report.html")
        check("new?line.sql" in result_txt, "安全：檔名中的換行被替換，不會打亂報告版面")
        check("檔案過大" in result_txt, "安全：超過大小上限的檔案列為讀取失敗")
        if os.name != "nt":
            check("不是一般檔案" in result_txt, "安全：具名管道（FIFO）列為讀取失敗，不會卡住")
            check("100% (3/3)" in result_txt, "安全：非 UTF-8 檔名的檔案照常比對，寫檔不會當掉")
        check("Content-Security-Policy" in html_txt and "default-src 'none'" in html_txt, "安全：report.html 帶 CSP，不載入任何外部資源或腳本")
        check("最多 100" in config_error("--config", str(wcfg), "--top", "101"), "安全：top 超過 100 時明確錯誤")

        import random
        rnd = random.Random(7)
        hard = {}
        for i in range(3000):
            m = 0
            for b in rnd.sample(range(60), rnd.randint(8, 12)):
                m |= 1 << b
            hard.setdefault(m, []).append(f"/p/{i}.sql")
        real_time = finder.SEARCH_TIME_LIMIT
        finder.SEARCH_TIME_LIMIT = 0.5
        t0 = __import__("time").perf_counter()
        try:
            res = finder.search_best_combos(hard, 5, 5)
        finally:
            finder.SEARCH_TIME_LIMIT = real_time
        took = __import__("time").perf_counter() - t0
        check(not res.exhaustive and took < 3 and res.combos and "不保證為全域最佳" in finder.budget_note(res),
              f"安全：搜尋超過時間上限即停止並標示不保證最佳（{took:.1f} 秒）")

        before = set(os.listdir(tmp))
        finder.atomic_write_text(tmp / "atomic.toml", "a = 1\n")
        finder.atomic_write_text(tmp / "atomic.toml", "a = 2\n")
        after = set(os.listdir(tmp)) - before
        check(after == {"atomic.toml"} and (tmp / "atomic.toml").read_text(encoding="utf-8") == "a = 2\n",
              "安全：設定檔以暫存檔＋取代的方式寫入，不留暫存檔")
    finally:
        os.chdir(old_cwd)

print("\n全部通過" if not failures else f"\n失敗 {len(failures)} 項")
sys.exit(1 if failures else 0)
