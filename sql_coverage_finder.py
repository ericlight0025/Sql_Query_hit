# -*- coding: utf-8 -*-
"""
SQL Coverage Finder V1.0

掃描多個資料夾內的 .sql / .txt 檔案，找出「最少幾支檔案」可以涵蓋使用者指定的全部欄位，
並顯示每支檔案的完整路徑。

- 只使用 Python 標準函式庫（Python 3.11+），可在 Windows 執行。
- 結果同時輸出到畫面、result.txt 與暗色主題的 report.html。
- 不解析 SQL、不連線資料庫、不呼叫 AI。
- 欄位可為中文、英文或中英混合（例如：交易序號、ACCOUNT_NO、客戶ID）。

用法：
    python sql_coverage_finder.py                         （讀取同目錄的 config.toml）
    python sql_coverage_finder.py --config my.toml --top 10
    python sql_coverage_finder.py --setup                 （互動式設定選單）
"""

import argparse
import bisect
import html
import math
import os
import re
import shutil
import stat
import sys
import tempfile
import time
import tomllib
import unicodedata
import webbrowser
from datetime import datetime
from collections import defaultdict
from pathlib import Path

# 預設掃描的副檔名（比對時不分大小寫），可在 config.toml 的 extensions 修改
SCAN_SUFFIXES = {".sql", ".txt"}

# 預設設定檔名
CONFIG_FILE = "config.toml"

# 識別字字元：Python 3 的 \w 為 Unicode 版本，包含英數、底線與中文字；另加 Oracle 允許的 $ #。
# 欄位前後若緊鄰這些字元，就不算「完整匹配」。
# 例：P.ACCOUNT_NO 命中 ACCOUNT_NO；ACCOUNT_NO_OLD 不命中；舊交易序號、交易序號_舊 不命中 交易序號。
WORD_CHAR = r"[\w$#]"

# 搜尋預算：DFS 最多展開的節點數，以及最長搜尋秒數。任一個超過即停止，並標示結果「不保證最佳」。
# 只限制節點數不夠：每個節點的工作量和檔案數成正比，欄位很多、每支命中很多時，
# 500 萬個節點可能要跑上好幾分鐘，看起來像當掉。
SEARCH_NODE_BUDGET = 5_000_000
SEARCH_TIME_LIMIT = 30.0

# 單一檔案大小上限：SQL 檔很少超過幾 MB；超過上限的檔案（例如誤放的大型 log）列為讀取失敗，避免吃光記憶體。
MAX_FILE_BYTES = 100 * 1024 * 1024

# 顯示前幾組結果的上限
MAX_TOP = 100

# 結果檔名（寫在執行時的目前目錄，每次覆寫）
RESULT_FILE = "result.txt"

# HTML 報告檔名（暗色主題，單一檔案，與 result.txt 內容一致）
REPORT_FILE = "report.html"


# ---------------------------------------------------------------------------
# 檔案讀取與解碼
# ---------------------------------------------------------------------------

def decode_bytes(data: bytes) -> tuple[str, str]:
    """
    依序嘗試常見編碼，回傳 (文字, 使用的編碼)。全部失敗時丟出 UnicodeDecodeError。

    順序很重要：
    1. 開頭有 UTF-16 BOM → utf-16（SSMS 存成 Unicode 時常見）
    2. utf-8-sig：同時處理 UTF-8 與 UTF-8 BOM
    3. cp950：繁體中文 Windows 的 ANSI 編碼
    刻意不使用 latin-1 或 errors='replace' 當備援：中文會變成亂碼，造成「看似掃描成功、其實漏判」。
    """
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16"), "utf-16"
    if b"\x00" in data:
        # 正常的 SQL 文字不會有 NUL 位元組。最常見的原因是「沒有 BOM 的 UTF-16」：
        # 若直接用 UTF-8 / CP950 解碼，英文會夾著 \x00、中文會變成亂碼，造成「看似成功、其實漏判」。
        # 依 0 位元組落在奇數或偶數位置判斷 LE / BE；判斷不出來就當成讀取失敗。
        return _decode_nul_bytes(data)
    last_error = None
    for encoding in ("utf-8-sig", "cp950"):
        try:
            return data.decode(encoding), encoding
        except UnicodeDecodeError as exc:
            last_error = exc
    raise UnicodeDecodeError(
        last_error.encoding, last_error.object, last_error.start, last_error.end,
        "無法以 UTF-8 / UTF-8 BOM / CP950 / UTF-16 解碼",
    )


# 正常文字檔不會出現的字元：控制字元（Tab、換行等除外）與 Unicode 非字元 U+FFFE / U+FFFF
_BAD_TEXT_CHARS = re.compile("[\x00-\x08\x0b\x0e-\x1f\ufffe\uffff]")


def _decode_nul_bytes(data: bytes) -> tuple[str, str]:
    """處理含 NUL 位元組的檔案：嘗試無 BOM 的 UTF-16，失敗則丟出 UnicodeDecodeError。"""
    if len(data) % 2 == 0:
        even_zeros = data[0::2].count(0)
        odd_zeros = data[1::2].count(0)
        high, low = max(even_zeros, odd_zeros), min(even_zeros, odd_zeros)
        # UTF-16 的 SQL 有大量英數（每個字的一半是 0），0 會集中在同一側；兩側都有很多 0 則多半是二進位檔
        if high >= len(data) // 2 * 0.1 and low <= high * 0.25:
            encoding = "utf-16-le" if odd_zeros > even_zeros else "utf-16-be"
            try:
                text = data.decode(encoding)
                if not _BAD_TEXT_CHARS.search(text):
                    return text, encoding
            except UnicodeDecodeError:
                pass
    pos = data.index(b"\x00")
    raise UnicodeDecodeError(
        "binary", data, pos, pos + 1,
        "檔案含 NUL 位元組，可能是沒有 BOM 的 UTF-16 或二進位檔",
    )


class NotRegularFileError(OSError):
    """不是一般檔案（具名管道、裝置等），或檔案過大。訊息直接顯示在「讀取失敗」。"""


def read_bytes_safely(path) -> bytes:
    """
    讀取一般檔案的全部內容（只讀一次）。
    - 具名管道（FIFO）、裝置等「不是一般檔案」的項目不讀取：直接 open 會一直等待資料而卡住整個掃描。
      POSIX 用 O_NONBLOCK 開啟，再用 fstat 確認是一般檔案，避免「檢查後才被換掉」的空檔。
    - 超過 MAX_FILE_BYTES 的檔案不讀取，避免誤放的大型檔案吃光記憶體。
    """
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise NotRegularFileError("不是一般檔案（例如具名管道或裝置），已略過")
        if info.st_size > MAX_FILE_BYTES:
            raise NotRegularFileError(
                f"檔案過大（{info.st_size / 1048576:.0f} MB，上限 {MAX_FILE_BYTES // 1048576} MB），已略過")
        chunks, total = [], 0
        while True:
            chunk = os.read(fd, 1 << 20)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_FILE_BYTES:  # 讀取期間檔案變大
                raise NotRegularFileError(f"檔案過大（上限 {MAX_FILE_BYTES // 1048576} MB），已略過")
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def read_text_file(path: Path) -> str:
    """讀取檔案（只讀一次 bytes）並解碼成文字。"""
    return decode_bytes(read_bytes_safely(path))[0]


# 顯示用文字中要替換的字元：控制字元（含 ESC，可被用來操控終端機畫面）、DEL、C1 控制字元，
# 以及無法編碼成 UTF-8 的「孤立代理字元」（Linux 的非 UTF-8 檔名、Windows 的異常檔名會產生，寫檔時會當掉）。
_UNSAFE_DISPLAY = re.compile("[\x00-\x1f\x7f-\x9f\ud800-\udfff]")


def safe_text(text) -> str:
    """把檔名、路徑、欄位等外來文字轉成可安全顯示與寫檔的文字（不影響比對，只用在輸出）。"""
    return _UNSAFE_DISPLAY.sub(lambda m: "\ufffd" if "\ud800" <= m.group() <= "\udfff" else "?", str(text))


# ---------------------------------------------------------------------------
# 欄位比對
# ---------------------------------------------------------------------------

def normalize_fields(raw_fields: list[str]) -> list[str]:
    """欄位去重（不分大小寫），保留第一次出現的寫法與順序。"""
    seen = set()
    fields = []
    for field in raw_fields:
        key = field.casefold()
        if key not in seen:
            seen.add(key)
            fields.append(field)
    return fields


def build_pattern(field: str) -> re.Pattern:
    """
    建立單一欄位的比對規則。
    只有當欄位的首／尾字元本身是識別字字元時，才檢查該側的邊界
    （行為類似 \\b，讓含括號等符號的欄位名稱也能正常比對）。
    """
    head = f"(?<!{WORD_CHAR})" if re.match(WORD_CHAR, field[0]) else ""
    tail = f"(?!{WORD_CHAR})" if re.match(WORD_CHAR, field[-1]) else ""
    return re.compile(head + re.escape(field) + tail, re.IGNORECASE)


class FieldMatcher:
    """把每支檔案的文字轉成欄位命中的 bitmask。"""

    def __init__(self, fields: list[str]):
        self.fields = fields
        # 每個欄位對應一個位元：第 i 個欄位 = 1 << i
        self.entries = [
            (1 << i, field.casefold(), build_pattern(field))
            for i, field in enumerate(fields)
        ]

    def match(self, text: str) -> int:
        """回傳命中欄位的 bitmask。先用子字串預篩（速度快），有出現才跑 regex 檢查邊界。"""
        folded = text.casefold()
        mask = 0
        for bit, folded_field, pattern in self.entries:
            if folded_field in folded and pattern.search(text):
                mask |= bit
        return mask


# ---------------------------------------------------------------------------
# 掃描資料夾
# ---------------------------------------------------------------------------

_IO_REPARSE_TAG_MOUNT_POINT = 0xA0000003  # Windows junction 的 reparse tag


def _is_junction(path: str) -> bool:
    """是否為 Windows 目錄連接（junction）。其他系統一律 False。OneDrive 等其他 reparse point 不受影響。"""
    if os.name != "nt":
        return False
    try:
        return getattr(os.lstat(path), "st_reparse_tag", 0) == _IO_REPARSE_TAG_MOUNT_POINT
    except OSError:
        return False


def iter_sql_files(folder: Path, errors: list[tuple[str, str]], suffixes: set[str] = SCAN_SUFFIXES):
    """遞迴列出資料夾內的 .sql / .txt 檔案。無法進入的子目錄記錄錯誤後繼續。"""
    def on_error(exc: OSError):
        errors.append((str(exc.filename or folder), f"無法讀取目錄：{exc.strerror or exc}"))

    for root, dirs, files in os.walk(folder, onerror=on_error):
        # os.walk 不會跟隨符號連結，但 Windows 的「目錄連接」（junction）不算符號連結，
        # 遇到指回上層的 junction 會無限往下鑽。跟符號連結一樣不進入。
        dirs[:] = [d for d in dirs if not _is_junction(os.path.join(root, d))]
        for name in files:
            if Path(name).suffix.lower() in suffixes:
                yield Path(root) / name


def scan(folders: list[str], matcher: FieldMatcher, suffixes: set[str] = SCAN_SUFFIXES):
    """
    掃描所有資料夾，回傳：
    - scanned：成功掃描的檔案數
    - hits：{完整路徑: 命中 bitmask}（只含命中 > 0 的檔案）
    - warnings：資料夾不存在等警告
    - errors：[(路徑, 錯誤原因)]，讀取失敗的檔案不會被當成「未命中」
    """
    scanned = 0
    hits: dict[str, int] = {}
    warnings: list[str] = []
    errors: list[tuple[str, str]] = []
    seen_paths = set()  # 資料夾清單互相重疊時，同一支檔案只算一次

    for folder_text in folders:
        folder = Path(folder_text)
        if not folder.is_dir():
            warnings.append(f"資料夾不存在，略過：{folder_text}")
            continue
        for path in iter_sql_files(folder, errors, suffixes):
            # 用 abspath 而不是 resolve()：Windows 的 resolve() 會把對應的網路磁碟機
            # （例如 U:\\Project）換成 \\\\server\\share\\... 的 UNC 路徑，跟設定檔寫的不一樣，不好找檔案。
            full_path = os.path.abspath(path)
            key = os.path.normcase(full_path)
            if key in seen_paths:
                continue
            seen_paths.add(key)
            try:
                text = read_text_file(path)
            except NotRegularFileError as exc:
                errors.append((full_path, str(exc)))
                continue
            except (OSError, UnicodeDecodeError) as exc:
                errors.append((full_path, f"{type(exc).__name__}: {exc}"))
                continue
            scanned += 1
            mask = matcher.match(text)
            if mask:
                hits[full_path] = mask
    return scanned, hits, warnings, errors


# ---------------------------------------------------------------------------
# 組合搜尋
# ---------------------------------------------------------------------------

class SearchResult:
    def __init__(self):
        self.combos: list[tuple[tuple, tuple[int, ...]]] = []  # [(排序鍵, mask 組合)]
        self.exhaustive = True       # 是否完整搜尋（未因預算中斷）
        self.completed_levels = 0    # 已完整搜尋到幾支檔案的組合
        self.nodes = 0


def search_best_combos(groups: dict[int, list[str]], max_files: int, top: int) -> SearchResult:
    """
    在「不同的覆蓋 mask」上做精確搜尋（集合覆蓋問題）。

    - 相同覆蓋集合的檔案已合併成一組（groups），只搜尋不同的 mask。
    - 逐層加深：先找 1 支檔案的組合，再找 2 支、3 支……
    - 排序鍵：(-覆蓋欄位數, 檔案數, 找到的順序)，即覆蓋率高優先，同覆蓋率時檔案數少優先。
    - 只保留「不冗餘」組合：組合中每支檔案都必須貢獻至少一個其他檔案沒有的欄位。
    - 分支定界：若某分支的覆蓋上界已不可能擠進前 N 名，就剪掉。
    - 展開節點超過 SEARCH_NODE_BUDGET 或超過 SEARCH_TIME_LIMIT 秒時停止，並標示結果不保證最佳。
    """
    result = SearchResult()
    deadline = time.perf_counter() + SEARCH_TIME_LIMIT
    # 依命中數由多到少排序，讓好的組合先被找到，剪枝更有效
    masks = sorted(groups, key=lambda m: (-m.bit_count(), min(groups[m])))
    count = len(masks)
    if count == 0:
        return result
    # 所有檔案聯集的欄位數：任何組合的覆蓋都不可能超過它，用來限制上界（新增數相加會重複計算）
    all_union = 0
    for m in masks:
        all_union |= m
    max_cover = all_union.bit_count()

    best: list[tuple[tuple, tuple[int, ...]]] = []

    def can_enter(upper_cover: int, file_count: int) -> bool:
        """
        覆蓋上界為 upper_cover、檔案數為 file_count 的組合，是否還可能進入前 N 名。
        前 N 名已滿時，必須「嚴格優於」第 N 名才算；覆蓋率與檔案數都相同的組合，以先找到者為準。
        這樣就不必列舉大量同分組合（例如上千組 100%、3 支），是效能的關鍵。
        """
        if len(best) < top:
            return True
        worst_neg_cover, worst_files, _ = best[-1][0]
        return (-upper_cover, file_count) < (worst_neg_cover, worst_files)

    def is_irredundant(chosen: list[int]) -> bool:
        """檢查組合中每個 mask 都有獨有的欄位。"""
        for i, m in enumerate(chosen):
            others = 0
            for j, o in enumerate(chosen):
                if j != i:
                    others |= o
            if m & ~others == 0:
                return False
        return True

    def record(chosen: list[int], cover: int):
        # 排序鍵：(-覆蓋欄位數, 檔案數, 找到的順序)。同分時先找到的排前面，結果固定可重現。
        key = (-cover.bit_count(), len(chosen), result.nodes)
        bisect.insort(best, (key, tuple(chosen)))
        del best[top:]

    class BudgetExceeded(Exception):
        pass

    def dfs(candidates: list[int], chosen: list[int], cover: int, k: int):
        """
        candidates：還可以選的 mask（只會往後選，避免同一組合重複出現）。
        每個節點：
        - 計算各候選的「新增欄位」(m & ~cover)；新增 0 個的直接淘汰（加入只會變成冗餘）。
        - 以新增數做桶排序（新增數 ≤ 欄位數，比一般排序快），由多到少展開。
        - 覆蓋上界 = 目前覆蓋數 + 前 r 個最大新增數（r = 剩餘名額），不可能進榜就剪掉。
        """
        result.nodes += 1
        if result.nodes > SEARCH_NODE_BUDGET:
            raise BudgetExceeded
        if result.nodes & 0xFF == 0 and time.perf_counter() > deadline:
            raise BudgetExceeded
        covered = cover.bit_count()
        if len(chosen) == k:
            if is_irredundant(chosen) and can_enter(covered, k):
                record(chosen, cover)
            return
        remain = k - len(chosen)
        not_cover = ~cover
        buckets: dict[int, list[int]] = {}
        n_cand = 0
        for m in candidates:
            g = (m & not_cover).bit_count()
            if g:
                buckets.setdefault(g, []).append(m)
                n_cand += 1
        if n_cand < remain:
            return
        ordered: list[int] = []
        gains: list[int] = []
        for n in sorted(buckets, reverse=True):
            ordered.extend(buckets[n])
            gains.extend([n] * len(buckets[n]))
        # 子樹只需要「還可能進榜」的候選：含某候選的組合，上界 = 目前覆蓋數
        # + 其他 (remain-1) 支的最大新增數總和 + 它自己的新增數；不夠就連同後面（新增更少）的一起捨棄。
        head = sum(gains[:remain - 1])
        cut = len(ordered)
        for i in range(remain - 1, len(ordered)):
            if not can_enter(min(covered + head + gains[i], max_cover), k):
                cut = i
                break
        ordered = ordered[:cut]
        gains = gains[:cut]
        for i in range(len(ordered) - remain + 1):
            upper = min(covered + sum(gains[i:i + remain]), max_cover)
            if not can_enter(upper, k):
                break  # 新增數遞減排列，後面的上界只會更小
            m = ordered[i]
            chosen.append(m)
            dfs(ordered[i + 1:], chosen, cover | m, k)
            chosen.pop()

    try:
        # 不冗餘的組合每支檔案至少獨佔 1 個欄位，所以檔案數不可能超過可命中的欄位數
        for k in range(1, min(max_files, count, max_cover) + 1):
            dfs(masks, [], 0, k)
            result.completed_levels = k
    except BudgetExceeded:
        result.exhaustive = False

    result.combos = best
    return result


# ---------------------------------------------------------------------------
# 輸出
# ---------------------------------------------------------------------------

def display_width(text: str) -> int:
    """終端機顯示寬度：中文等全形字元佔 2 格。"""
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in text)


def pad(text: str, width: int) -> str:
    """依顯示寬度補空白，讓中文表格對齊。"""
    return text + " " * max(0, width - display_width(text))


def mask_to_fields(mask: int, fields: list[str]) -> list[str]:
    return [f for i, f in enumerate(fields) if mask & (1 << i)]


def order_for_display(combo: tuple[int, ...], groups: dict[int, list[str]] | None = None) -> list[tuple[int, int]]:
    """
    組合內檔案的顯示順序：每次挑「新增欄位最多」的檔案，讓累計數字盡快上升；
    新增數相同時，命中多的優先，再相同則依路徑排序（結果固定）。
    回傳 [(mask, 新增欄位 mask)]。只影響顯示，不影響排名。
    """
    rest = list(combo)
    cover = 0
    ordered = []
    while rest:
        m = min(rest, key=lambda x: (-(x & ~cover).bit_count(), -x.bit_count(),
                                     min(groups[x]) if groups else ""))
        ordered.append((m, m & ~cover))
        cover |= m
        rest.remove(m)
    return ordered


def combo_cover(combo: tuple[int, ...]) -> int:
    cover = 0
    for m in combo:
        cover |= m
    return cover


def percent(cover_count: int, total: int) -> str:
    return f"{cover_count * 100 // total}%" if cover_count < total else "100%"


def budget_note(search: SearchResult) -> str:
    done = (f"已完整搜尋 1～{search.completed_levels} 支檔案的組合" if search.completed_levels
            else "連 1 支檔案的組合都還沒搜尋完")
    return (f"搜尋因效能限制（{SEARCH_TIME_LIMIT:.0f} 秒或 {SEARCH_NODE_BUDGET:,} 個節點）提前結束（{done}），"
            "以下結果不保證為全域最佳。")


def build_report(fields, scanned, hits, groups, warnings, errors, search, max_files) -> str:
    total = len(fields)
    lines = []
    out = lines.append

    out("SQL Coverage Finder")
    out("===================")
    out(f"搜尋完成 · {scanned} 支檔案 · {total} 個需求欄位 · 命中 {len(hits)} 支")

    for w in warnings:
        out(f"⚠ {w}")

    if not search.combos:
        out("")
        out("沒有任何檔案命中需求欄位（0 筆結果）。")
        out(f"缺少欄位   : {'、'.join(fields)}")
    else:
        best_key, best_combo = search.combos[0]
        best_cover = combo_cover(best_combo)
        cover_count = best_cover.bit_count()
        missing = mask_to_fields(((1 << total) - 1) & ~best_cover, fields)

        out("已找到完整覆蓋" if cover_count == total else f"未找到完整覆蓋（最多 {max_files} 支檔案）")
        if not search.exhaustive:
            out(f"⚠ {budget_note(search)}")
        out("")
        out(f"最佳覆蓋率 : {percent(cover_count, total)} ({cover_count}/{total})")
        out(f"所需檔案   : {len(best_combo)} 支")
        out(f"缺少欄位   : {len(missing)}" + (f"（{'、'.join(missing)}）" if missing else ""))
        out("")
        out("最佳組合 #1")
        out("-----------")

        running = 0
        for idx, (m, added) in enumerate(order_for_display(best_combo, groups), 1):
            running |= m
            path = min(groups[m])
            out(f"[{idx}] {pad(Path(path).name, 24)} 累計 {running.bit_count()}/{total}")
            out(f"    {path}")
            for f in mask_to_fields(added, fields):
                out(f"    + {f}")
            already = mask_to_fields(m & ~added, fields)
            if already:
                out(f"    （另含已涵蓋：{'、'.join(already)}）")
            same = sorted(groups[m])[1:]
            if same:
                out(f"    同覆蓋檔案（{len(same)}）：")
                for p in same:
                    out(f"      {p}")
        out("")
        if missing:
            out(f"總覆蓋率 {cover_count} / {total} · 缺少：{'、'.join(missing)}")
        else:
            out(f"總覆蓋率 {cover_count} / {total} · 全部需求欄位皆有找到")

        # 候選組合排名表
        out("")
        out(f"候選組合排名（前 {len(search.combos)} 組）")
        header = ("排名", "SQL 組合", "覆蓋率", "支數")
        rows = []
        for rank, (key, combo) in enumerate(search.combos, 1):
            names = " + ".join(Path(min(groups[m])).name for m, _ in order_for_display(combo, groups))
            c = combo_cover(combo).bit_count()
            rows.append((str(rank), names, percent(c, total), str(len(combo))))
        widths = [display_width(h) for h in header]
        for row in rows:
            widths = [max(w, display_width(cell)) for w, cell in zip(widths, row)]
        out("  ".join(pad(c, w) for c, w in zip(header, widths)).rstrip())
        for row in rows:
            out("  ".join(pad(c, w) for c, w in zip(row, widths)).rstrip())

        # 每個候選組合的完整路徑（方便直接開檔）
        out("")
        out("候選組合檔案路徑")
        for rank, (key, combo) in enumerate(search.combos, 1):
            cover = combo_cover(combo)
            miss = mask_to_fields(((1 << total) - 1) & ~cover, fields)
            out(f"#{rank}  {percent(cover.bit_count(), total)} ({cover.bit_count()}/{total})"
                + (f"  缺少：{'、'.join(miss)}" if miss else ""))
            for m, _ in order_for_display(combo, groups):
                out(f"    {min(groups[m])}")

    if errors:
        out("")
        out(f"⚠ 讀取失敗（{len(errors)} 支，未納入搜尋，可能影響結果）")
        for path, reason in errors:
            out(f"    {path}")
            out(f"      {reason}")

    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# HTML 報告（暗色主題、單一檔案、不需網路）
# ---------------------------------------------------------------------------

HTML_CSS = """
:root{--bg:#0b0f14;--panel:#121820;--panel2:#0e141b;--line:#1f2a36;--text:#e6edf3;--muted:#8b98a8;
--accent:#5eead4;--accent2:#34d399;--warn:#fbbf24;--bad:#f87171;--chip:#15202b;--chip-line:#2a3a4a;--mono:Consolas,"Cascadia Mono","Courier New",monospace}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);font-family:"Segoe UI","Microsoft JhengHei","Noto Sans TC",system-ui,sans-serif;font-size:14px;line-height:1.55}
a{color:var(--accent)}
.top{display:flex;justify-content:space-between;align-items:center;padding:14px 48px;border-bottom:1px solid var(--line);background:var(--panel2)}
.brand{font-weight:700;letter-spacing:.2px}.brand span{color:var(--accent);font-family:var(--mono);margin-right:8px}
.top small{color:var(--muted);letter-spacing:2px;font-size:11px}
.wrap{max-width:1100px;margin:0 auto;padding:32px 48px 64px}
.eyebrow{color:var(--accent);font-size:11px;letter-spacing:3px;font-weight:700;margin-bottom:6px}
h1{font-size:30px;margin:0 0 6px}h2{font-size:20px;margin:0}
.sub{color:var(--muted);display:flex;justify-content:space-between;align-items:center;gap:16px;flex-wrap:wrap}
.pill{border:1px solid var(--accent);color:var(--accent);border-radius:999px;padding:4px 14px;font-size:12px;white-space:nowrap}
.pill.warn{border-color:var(--warn);color:var(--warn)}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:14px;margin:26px 0 14px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:18px 20px}
.card .k{color:var(--muted);font-size:12px;margin-bottom:8px}.card .v{font-size:26px;font-weight:700}.card .v small{font-size:13px;color:var(--muted);font-weight:400;margin-left:4px}
.hero{display:grid;grid-template-columns:1.1fr 1fr;background:var(--panel);border:1px solid var(--line);border-radius:12px;overflow:hidden;margin-bottom:28px}
.hero>div{padding:26px 28px}.hero>div+div{border-left:1px solid var(--line);background:var(--panel2)}
.ring{display:flex;align-items:center;gap:26px}
.ring svg{width:140px;height:140px;flex:none}
.ring .pct{font-size:30px;font-weight:800;fill:var(--text)}.ring .lbl{font-size:10px;fill:var(--muted)}
.ring h3{margin:0 0 6px;font-size:18px}.big{font-size:22px}.big small{color:var(--muted);font-size:16px}
.muted{color:var(--muted)}
.tabs{display:flex;gap:22px;margin:0 0 30px;color:var(--muted);font-size:13px}.tabs a{color:var(--muted);text-decoration:none}.tabs a:hover{color:var(--text)}
.sec{display:flex;justify-content:space-between;align-items:end;margin:40px 0 14px}
.file{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:20px 22px;margin-bottom:14px}
.file .head{display:flex;align-items:center;gap:14px;margin-bottom:12px}
.idx{width:30px;height:30px;border-radius:7px;background:#0f2a26;color:var(--accent);display:inline-flex;align-items:center;justify-content:center;font-family:var(--mono);font-size:12px;font-weight:700;flex:none}
.file .name{font-size:17px;font-weight:700;word-break:break-all}.file .cum{margin-left:auto;color:var(--muted);white-space:nowrap}.file .cum b{color:var(--accent)}
.path{font-family:var(--mono);font-size:12px;background:var(--panel2);border:1px solid var(--line);border-radius:8px;padding:9px 12px;word-break:break-all;user-select:all}
.chips{display:flex;flex-wrap:wrap;gap:8px;margin-top:8px}
.chip{border:1px solid var(--chip-line);background:var(--chip);border-radius:7px;padding:4px 10px;font-size:12px;color:var(--accent)}
.chip.dim{color:var(--muted);border-style:dashed}.chip.bad{color:var(--bad);border-color:#4a2a2a;background:#1f1416}.chip.ok{color:var(--accent2)}
.lab{color:var(--muted);font-size:12px;margin-top:14px}
details{margin-top:12px}summary{cursor:pointer;color:var(--muted);font-size:13px}summary .n{display:inline-block;background:var(--chip);border:1px solid var(--chip-line);border-radius:5px;padding:0 7px;margin-left:6px;font-size:11px}
details .path{margin-top:8px}
table{width:100%;border-collapse:collapse;background:var(--panel);border:1px solid var(--line);border-radius:12px;overflow:hidden}
th,td{text-align:left;padding:13px 16px;border-top:1px solid var(--line)}th{white-space:nowrap;color:var(--muted);font-weight:600;font-size:12px;background:var(--panel2);border-top:0}
td.r{font-family:var(--mono);color:var(--accent)}td.c{color:var(--warn);font-weight:700;white-space:nowrap}td.n{white-space:nowrap}.mono{font-family:var(--mono)}
.combo .sep{color:var(--muted);margin:0 6px}
.note{border-left:3px solid var(--warn);background:#1a1712;padding:12px 16px;border-radius:0 8px 8px 0;margin:14px 0;color:#f3e2a8}
.err{border-left:3px solid var(--bad);background:#1c1214;padding:12px 16px;border-radius:0 8px 8px 0;margin:14px 0}
.err .path{margin-top:6px}.err .why{color:var(--muted);font-size:12px;margin:4px 0 10px}
footer{margin-top:48px;color:var(--muted);font-size:12px;border-top:1px solid var(--line);padding-top:16px}
@media(max-width:760px){.top,.wrap{padding-left:16px;padding-right:16px}.hero{grid-template-columns:1fr}.hero>div+div{border-left:0;border-top:1px solid var(--line)}}
"""


def _h(text) -> str:
    """HTML escape。"""
    return html.escape(str(text), quote=True)


def _chips(names, cls="") -> str:
    return '<div class="chips">' + "".join(f'<span class="chip {cls}">{_h(n)}</span>' for n in names) + "</div>"


def build_html(fields, scanned, hits, groups, warnings, errors, search, max_files, top, elapsed, folders) -> str:
    """產生暗色主題的 HTML 報告，內容與文字報告一致。"""
    total = len(fields)
    full = (1 << total) - 1
    out = []
    o = out.append

    if search.combos:
        best_key, best_combo = search.combos[0]
        best_cover = combo_cover(best_combo)
        cover_count = best_cover.bit_count()
        missing = mask_to_fields(full & ~best_cover, fields)
        found_all = cover_count == total
    else:
        best_combo, best_cover, cover_count, missing, found_all = (), 0, 0, list(fields), False
    pct = cover_count * 100 / total if total else 0
    pct_text = percent(cover_count, total)  # 與文字報告相同的顯示方式（無條件捨去，避免 99.5% 顯示成 100%）
    # 圓環：半徑 54，周長約 339
    circ = 2 * math.pi * 54
    dash = circ * pct / 100

    status_pill = '<span class="pill">● 搜尋完成</span>' if search.exhaustive else '<span class="pill warn">● 搜尋提前結束</span>'
    o(f"""<!doctype html><html lang="zh-Hant"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'">
<title>SQL Coverage Finder 報告</title>
<style>{HTML_CSS}</style></head><body>
<div class="top"><div class="brand"><span>&lt;/&gt;</span>SQL Coverage Finder</div><small>LOCAL SEARCH REPORT</small></div>
<div class="wrap">
<div class="eyebrow">COVERAGE REPORT</div><h1>欄位覆蓋分析</h1>
<div class="sub"><div>從 SQL 與 TXT 檔案中，找出最接近需求的組合。產生時間 {_h(datetime.now().strftime('%Y-%m-%d %H:%M:%S'))}</div>{status_pill}</div>
<div class="cards">
<div class="card"><div class="k">已比對檔案</div><div class="v">{scanned:,}<small>支</small></div></div>
<div class="card"><div class="k">需求欄位</div><div class="v">{total}<small>個</small></div></div>
<div class="card"><div class="k">命中檔案</div><div class="v">{len(hits):,}<small>支</small></div></div>
<div class="card"><div class="k">掃描時間</div><div class="v">{elapsed:.3f}<small>秒</small></div></div>
</div>""")

    if found_all:
        right = "<h3 style='margin:0 0 8px'>需求已完整涵蓋</h3><div class='muted'>所有需求欄位都已找到。</div>"
    elif search.combos:
        right = f"<h3 style='margin:0 0 8px'>缺少 {len(missing)} 個欄位</h3><div class='muted'>以下欄位在最多 {max_files} 支檔案的組合中仍然找不到：</div>" + _chips(missing, "bad")
    else:
        right = "<h3 style='margin:0 0 8px'>沒有任何檔案命中</h3><div class='muted'>所有需求欄位都找不到，請確認欄位名稱與資料夾。</div>"
    headline = "已找到完整覆蓋" if found_all else ("未找到完整覆蓋" if search.combos else "0 筆結果")
    need = f"所需 {len(best_combo)} 支 · 最多組合 {max_files} 支" if search.combos else f"最多組合 {max_files} 支"
    o(f"""<div class="hero"><div><div class="ring">
<svg viewBox="0 0 140 140"><circle cx="70" cy="70" r="54" fill="none" stroke="#1f2a36" stroke-width="10"/>
<circle cx="70" cy="70" r="54" fill="none" stroke="{'#5eead4' if found_all else '#fbbf24'}" stroke-width="10" stroke-linecap="round"
 stroke-dasharray="{dash:.1f} {circ:.1f}" transform="rotate(-90 70 70)"/>
<text x="70" y="66" text-anchor="middle" class="pct">{pct_text}</text><text x="70" y="86" text-anchor="middle" class="lbl">欄位覆蓋率</text></svg>
<div><h3>{headline}</h3><div class="big">{cover_count} <small>/ {total}</small></div><div class="muted">{need}</div></div>
</div></div><div>{right}</div></div>""")

    if not search.exhaustive:
        o(f'<div class="note">⚠ {_h(budget_note(search))}</div>')
    if errors:
        o(f'<div class="note">⚠ 有 {len(errors)} 支檔案無法讀取，未納入搜尋，可能影響結果。詳見「讀取失敗」。</div>')

    o('<div class="tabs"><a href="#best">最佳組合</a><a href="#rank">候選排名</a><a href="#paths">檔案路徑</a><a href="#fields">需求清單</a>'
      + ('<a href="#errors">讀取失敗</a>' if errors else "") + "</div>")

    if search.combos:
        o(f'<div class="sec" id="best"><div><div class="eyebrow">BEST COMBINATION</div><h2>最佳組合 #1</h2></div>'
          f'<div class="muted">{len(best_combo)} 支檔案 · {cover_count}/{total} 個欄位</div></div>')
        running = 0
        for idx, (m, added) in enumerate(order_for_display(best_combo, groups), 1):
            running |= m
            paths = sorted(groups[m])
            path = paths[0]
            added_names = mask_to_fields(added, fields)
            already = mask_to_fields(m & ~added, fields)
            o(f'<div class="file"><div class="head"><span class="idx">{idx:02d}</span><span class="name">{_h(Path(path).name)}</span>'
              f'<span class="cum">累計 <b>{running.bit_count()}/{total}</b></span></div>'
              f'<div class="path">{_h(path)}</div>'
              f'<div class="lab">新增 {len(added_names)} 個欄位</div>{_chips(added_names)}')
            if already:
                o(f'<div class="lab">另含已涵蓋 {len(already)} 個</div>{_chips(already, "dim")}')
            if len(paths) > 1:
                o(f'<details><summary>同覆蓋檔案<span class="n">{len(paths) - 1}</span></summary>'
                  + "".join(f'<div class="path">{_h(p)}</div>' for p in paths[1:]) + "</details>")
            o("</div>")

        o(f'<div class="sec" id="rank"><div><div class="eyebrow">TOP MATCHES</div><h2>候選組合排名</h2></div><div class="muted">前 {len(search.combos)} 組</div></div>')
        o("<table><tr><th>排名</th><th>SQL 組合</th><th>覆蓋率</th><th>檔案數</th><th>缺少</th></tr>")
        for rank, (key, combo) in enumerate(search.combos, 1):
            cover = combo_cover(combo)
            names = '<span class="sep">+</span>'.join(f'<span class="mono">{_h(Path(min(groups[m])).name)}</span>' for m, _ in order_for_display(combo, groups))
            miss = mask_to_fields(full & ~cover, fields)
            o(f'<tr><td class="r">{rank:02d}</td><td class="combo">{names}</td><td class="c">{percent(cover.bit_count(), total)}</td>'
              f'<td class="n">{len(combo)} 支</td><td class="muted">{_h("、".join(miss)) if miss else "—"}</td></tr>')
        o("</table>")

        o('<div class="sec" id="paths"><div><div class="eyebrow">FILE PATHS</div><h2>候選組合檔案路徑</h2></div></div>')
        for rank, (key, combo) in enumerate(search.combos, 1):
            cover = combo_cover(combo)
            o(f'<details {"open" if rank == 1 else ""}><summary>#{rank} · {percent(cover.bit_count(), total)}（{cover.bit_count()}/{total}）· {len(combo)} 支</summary>'
              + "".join(f'<div class="path">{_h(min(groups[m]))}</div>' for m, _ in order_for_display(combo, groups)) + "</details>")

    o('<div class="sec" id="fields"><div><div class="eyebrow">REQUIRED FIELDS</div><h2>需求清單</h2></div>'
      f'<div class="muted">找到 {cover_count} · 缺少 {total - cover_count}</div></div>')
    o('<div class="chips">' + "".join(
        f'<span class="chip {"ok" if best_cover & (1 << i) else "bad"}">{_h(f)}</span>' for i, f in enumerate(fields)) + "</div>")
    o('<div class="lab">掃描資料夾</div>' + "".join(f'<div class="path" style="margin-top:6px">{_h(f)}</div>' for f in folders))
    if warnings:
        o('<div class="lab">警告</div>' + "".join(f'<div class="note">{_h(w)}</div>' for w in warnings))

    if errors:
        o(f'<div class="sec" id="errors"><div><div class="eyebrow">READ ERRORS</div><h2>讀取失敗</h2></div><div class="muted">{len(errors)} 支，未納入搜尋</div></div>')
        o('<div class="err">' + "".join(f'<div class="path">{_h(p)}</div><div class="why">{_h(r)}</div>' for p, r in errors) + "</div>")

    o('<footer>SQL Coverage Finder · 僅比對文字中的完整識別字，不解析 SQL 語法；註解中的欄位也會命中。</footer></div></body></html>')
    return "\n".join(out)


# ---------------------------------------------------------------------------
# 主程式
# ---------------------------------------------------------------------------

class ConfigError(Exception):
    """設定檔內容錯誤，訊息會直接顯示給使用者。"""


def clean_item(text: str) -> str:
    """去除 BOM、零寬空白與前後空白（含全形空白）。"""
    return str(text).replace("\ufeff", "").replace("\u200b", "").strip()


def load_config(path: Path) -> dict:
    """
    讀取 TOML 設定檔（Python 3.11 內建 tomllib，不需安裝套件）。
    - 先用與 SQL 檔相同的解碼規則讀取，並移除 BOM：記事本存成「UTF-8 (BOM)」也能讀。
    - Windows 路徑請用單引號：'U:\\Project\\SQL'。雙引號字串裡的 \\P 會被當成跳脫字元而報錯。
    """
    text = read_text_file(path).replace("\ufeff", "")
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        hint = ""
        if "escape" in str(exc).lower():
            hint = "\n提示：Windows 路徑請改用單引號，例如 'U:\\Project\\SQL'，或把 \\ 寫成 \\\\。"
        raise ConfigError(f"設定檔格式錯誤（{path}）：{exc}{hint}") from exc

    known = {"folders", "fields", "max_files", "top", "extensions", "output_dir", "html"}
    unknown = sorted(set(data) - known)
    if unknown:
        print(f"⚠ 設定檔有不認得的項目，已忽略：{safe_text(', '.join(unknown))}", file=sys.stderr)

    def str_list(key):
        value = data.get(key)
        if value is None:
            return None
        if isinstance(value, str):
            value = [value]
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise ConfigError(f"設定檔的 {key} 必須是字串清單，例如 {key} = [\"A\", \"B\"]")
        return [c for c in (clean_item(v) for v in value) if c]

    def positive_int(key):
        value = data.get(key)
        if value is None:
            return None
        if not isinstance(value, int) or isinstance(value, bool) or value < 1:
            raise ConfigError(f"設定檔的 {key} 必須是 ≥ 1 的整數")
        return value

    config = {
        "folders": str_list("folders"),
        "fields": str_list("fields"),
        "max_files": positive_int("max_files"),
        "top": positive_int("top"),
        "extensions": str_list("extensions"),
        "output_dir": data.get("output_dir"),
        "html": data.get("html"),
    }
    if config["output_dir"] is not None and not isinstance(config["output_dir"], str):
        raise ConfigError("設定檔的 output_dir 必須是字串")
    if config["html"] is not None and not isinstance(config["html"], bool):
        raise ConfigError("設定檔的 html 必須是 true 或 false")
    return config


# ---------------------------------------------------------------------------
# 互動式設定選單（--setup）：只用 input()，Windows 命令列視窗直接可用，不需安裝 curses
# ---------------------------------------------------------------------------

DEFAULTS = {"folders": [], "fields": [], "max_files": 5, "top": 5,
            "extensions": [".sql", ".txt"], "output_dir": ".", "html": False}


def atomic_write_text(path: Path, text: str, encoding: str = "utf-8") -> None:
    """
    先寫到同資料夾的暫存檔，再一次換掉原檔：存到一半當機或磁碟滿時，原本的設定檔不會變成半個檔案。
    """
    path = Path(path)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent.resolve()))
    try:
        with os.fdopen(fd, "w", encoding=encoding, newline="") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def toml_str(text: str) -> str:
    """字串轉成 TOML。能用單引號（不處理跳脫，Windows 路徑最安全）就用單引號，否則用雙引號並跳脫。"""
    if "'" not in text and not any(ord(c) < 32 or c == "\x7f" for c in text):
        return f"'{text}'"
    out = []
    for c in text:
        if c in '"\\':
            out.append("\\" + c)
        elif ord(c) < 32 or c == "\x7f":
            out.append(f"\\u{ord(c):04x}")
        else:
            out.append(c)
    return '"' + "".join(out) + '"'


def toml_list(items: list[str]) -> str:
    if not items:
        return "[]"
    return "[\n" + "".join(f"  {toml_str(i)},\n" for i in items) + "]"


def render_config(cfg: dict) -> str:
    """把設定寫成帶註解的 config.toml 內容（格式與範例檔相同）。"""
    return f"""# ==========================================================
#  SQL Coverage Finder 設定檔
#  改完存檔後，雙擊 run.bat 即可執行；雙擊 setup.bat 可用選單修改。
#  可用記事本編輯，存成 UTF-8 或 UTF-8 (BOM) 都可以。
# ==========================================================

# 要掃描的資料夾（會連同子目錄一起掃描）
# Windows 路徑請用「單引號」，反斜線不用改：'U:\\Project\\SQL'
folders = {toml_list(cfg["folders"])}

# 需求欄位：中文、英文、中英混合都可以，不分大小寫
fields = {toml_list(cfg["fields"])}

# 一組最多幾支檔案（3～5 通常就夠）
max_files = {cfg["max_files"]}

# 顯示前幾組結果
top = {cfg["top"]}

# 要掃描的副檔名（不分大小寫）
extensions = [{", ".join(toml_str(e) for e in cfg["extensions"])}]

# result.txt（與 report.html）的存放資料夾（"." 代表目前資料夾）
output_dir = {toml_str(cfg["output_dir"])}

# 是否另外產生暗色主題的 report.html（result.txt 一定會產生）
html = {"true" if cfg["html"] else "false"}
"""


def split_items(text: str) -> list[str]:
    """一行可輸入多個項目，以逗號、頓號、分號或 Tab 分隔。"""
    return [c for c in (clean_item(x) for x in re.split(r"[,，、;；\t]", text)) if c]


def _ask(prompt: str) -> str:
    try:
        return input(prompt)
    except EOFError:
        raise KeyboardInterrupt


def edit_list(title: str, items: list[str], is_folder: bool) -> list[str]:
    """清單編輯：新增（可一次貼上多行）、刪除、清空。"""
    items = list(items)
    while True:
        print(f"\n── {title}（{len(items)} 個）──")
        for i, item in enumerate(items, 1):
            mark = ""
            if is_folder and not Path(item).is_dir():
                mark = "   ⚠ 找不到這個資料夾"
            print(f"  {i:>2}. {safe_text(item)}{mark}")
        if not items:
            print("  （空的）")
        print("\n  a 新增   d 編號 刪除（例：d 3 或 d 2,5）   c 清空   Enter 返回")
        cmd = _ask("> ").strip()
        low = cmd.lower()
        if not cmd:
            return items
        if low == "a":
            if is_folder:
                print("  輸入資料夾路徑，一行一個（可直接從檔案總管複製貼上）；空白行結束。")
            else:
                print("  輸入欄位，一行一個，或用逗號／頓號分隔（可整段貼上）；空白行結束。")
            while True:
                line = _ask("  + ")
                if not line.strip():
                    break
                new = [clean_item(line).strip('"')] if is_folder else split_items(line)
                for n in new:
                    key = n.casefold()
                    if n and all(key != x.casefold() for x in items):
                        items.append(n)
                    elif n:
                        print(f"    已存在，略過：{safe_text(n)}")
        elif low.startswith("d"):
            nums = set()
            for part in re.split(r"[,\s]+", cmd[1:].strip()):
                if part.isdigit() and 1 <= int(part) <= len(items):
                    nums.add(int(part))
            if not nums:
                print("  請輸入要刪除的編號，例如 d 3")
                continue
            items = [x for i, x in enumerate(items, 1) if i not in nums]
        elif low == "c":
            if _ask("  確定要清空？(y/N) ").strip().lower() == "y":
                items = []
        else:
            print("  看不懂這個指令。")


def ask_int(title: str, current: int, maximum: int | None = None) -> int:
    while True:
        text = _ask(f"{title}（目前 {current}，Enter 不變）：").strip()
        if not text:
            return current
        if text.isdigit() and 1 <= int(text) <= (maximum or int(text)):
            return int(text)
        print(f"  請輸入 1～{maximum} 的整數。" if maximum else "  請輸入 ≥ 1 的整數。")


def _load_setup_config(config_path: Path) -> tuple[dict, str]:
    """讀入現有設定檔當作編輯起點；讀不了就用預設值，並回傳警告文字。"""
    cfg = {k: (list(v) if isinstance(v, list) else v) for k, v in DEFAULTS.items()}
    warning = ""
    if config_path.is_file():
        try:
            loaded = load_config(config_path)
            cfg.update({k: v for k, v in loaded.items() if v is not None})
            cfg["fields"] = normalize_fields(cfg["fields"])
        except (ConfigError, OSError, UnicodeDecodeError) as exc:
            warning = f"無法讀取現有設定檔，改用預設值開始：{exc}"
    return cfg, warning


def setup_menu(config_path: Path) -> bool:
    """
    互動式編輯 config.toml。回傳 True 代表使用者選擇「存檔並執行」。
    已存在的設定檔會先讀進來；格式錯誤時以預設值開始（存檔前不會覆蓋）。
    """
    cfg, warning = _load_setup_config(config_path)
    if warning:
        print(f"⚠ {warning}")
    original = render_config(cfg)

    while True:
        folders_ok = sum(Path(f).is_dir() for f in cfg["folders"])
        print("\n==========================================================")
        print(f" SQL Coverage Finder 設定　{safe_text(os.path.abspath(config_path))}")
        print("==========================================================")
        print(f"  1. 掃描資料夾     {len(cfg['folders'])} 個"
              + (f"（{len(cfg['folders']) - folders_ok} 個找不到）" if folders_ok < len(cfg["folders"]) else ""))
        for f in cfg["folders"][:3]:
            print(f"                    {safe_text(f)}")
        if len(cfg["folders"]) > 3:
            print(f"                    …另 {len(cfg['folders']) - 3} 個")
        preview = safe_text("、".join(cfg["fields"][:8])) + ("…" if len(cfg["fields"]) > 8 else "")
        print(f"  2. 需求欄位       {len(cfg['fields'])} 個  {preview}")
        print(f"  3. 一組最多幾支   {cfg['max_files']}")
        print(f"  4. 顯示前幾組     {cfg['top']}")
        print(f"  5. 副檔名         {' '.join(cfg['extensions'])}")
        print(f"  6. 輸出資料夾     {cfg['output_dir']}")
        print(f"  7. HTML 報告      {'產生' if cfg['html'] else '不產生'}（輸入 7 切換）")
        changed = render_config(cfg) != original
        print("\n  s 存檔   r 存檔並執行搜尋   q 離開" + ("（有未存檔的修改）" if changed else ""))
        cmd = _ask("> ").strip().lower()
        if cmd == "1":
            cfg["folders"] = edit_list("掃描資料夾", cfg["folders"], is_folder=True)
        elif cmd == "2":
            cfg["fields"] = edit_list("需求欄位", cfg["fields"], is_folder=False)
        elif cmd == "3":
            cfg["max_files"] = ask_int("一組最多幾支檔案", cfg["max_files"])
        elif cmd == "4":
            cfg["top"] = ask_int("顯示前幾組結果", cfg["top"], MAX_TOP)
        elif cmd == "5":
            text = _ask(f"副檔名，以空白或逗號分隔（目前 {' '.join(cfg['extensions'])}，Enter 不變）：").strip()
            exts = [("." + e.lstrip("*.")).lower() for e in re.split(r"[,\s，、]+", text) if e.lstrip("*.")]
            if exts:
                cfg["extensions"] = list(dict.fromkeys(exts))
        elif cmd == "6":
            text = clean_item(_ask(f"輸出資料夾（目前 {cfg['output_dir']}，Enter 不變）：")).strip('"')
            if text:
                cfg["output_dir"] = text
        elif cmd == "7":
            cfg["html"] = not cfg["html"]
        elif cmd in ("s", "r"):
            problems = []
            if not cfg["folders"]:
                problems.append("還沒有設定掃描資料夾")
            if not cfg["fields"]:
                problems.append("還沒有設定需求欄位")
            if problems and cmd == "r":
                print("  無法執行：" + "、".join(problems))
                continue
            text = render_config(cfg)
            try:
                tomllib.loads(text)  # 存檔前自我檢查，確保寫出去的一定讀得回來
                atomic_write_text(config_path, text)
            except (OSError, UnicodeError, tomllib.TOMLDecodeError) as exc:
                print(f"  ⚠ 存檔失敗：{exc}")
                continue
            original = text
            print(f"  已存檔：{safe_text(os.path.abspath(config_path))}" + (f"（注意：{'、'.join(problems)}）" if problems else ""))
            if cmd == "r":
                return True
        elif cmd == "q":
            if changed and _ask("  有未存檔的修改，確定離開？(y/N) ").strip().lower() != "y":
                continue
            return False
        else:
            print("  請輸入選單上的編號或字母。")


# ---------------------------------------------------------------------------
# 全螢幕設定介面（TUI）：只用標準函式庫（ANSI 跳脫碼 + Windows 的 msvcrt / Unix 的 termios）
# 方向鍵選取、Enter 修改。不是互動式終端機（TTY）時，自動改用上面的文字選單。
# 為避免 CJK 終端機對「全形／半形不明字元」寬度不一致，畫面不使用框線字元，只用色塊。
# ---------------------------------------------------------------------------

C_RESET = "\x1b[0m"
C_BAR = "\x1b[48;5;23m\x1b[38;5;195m\x1b[1m"      # 標題列
C_SEL = "\x1b[48;5;30m\x1b[38;5;231m\x1b[1m"      # 選取列
C_HINT = "\x1b[48;5;236m\x1b[38;5;250m"           # 底部操作提示
C_DIM = "\x1b[38;5;245m"
C_ACC = "\x1b[38;5;86m"
C_WARN = "\x1b[38;5;214m"
C_BAD = "\x1b[38;5;203m"
C_CURSOR = "\x1b[7m"


def _enable_ansi():
    """
    Windows 10 以上要先開啟「虛擬終端機處理」，ANSI 色碼才會生效。
    回傳還原用的 (handle, 原本的模式)；非 Windows 回傳 None。開啟失敗時丟出 OSError（改用文字選單）。
    不用 os.system("") 這種呼叫 cmd 的舊技巧：不需要為了顏色啟動外部程式。
    """
    if os.name != "nt":
        return None
    import ctypes
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.GetStdHandle(-11)
    mode = ctypes.c_uint32()
    if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
        raise OSError("不是 Windows 主控台")
    if not kernel32.SetConsoleMode(handle, mode.value | 0x0004):
        raise OSError("這個主控台不支援 ANSI 色碼（需要 Windows 10 以上）")
    return handle, mode.value


class _TuiTerminal:
    """進入全螢幕（備用螢幕、隱藏游標、Unix 切到 cbreak）；離開時一定還原。"""

    def __enter__(self):
        self._console = _enable_ansi()
        self._old = None
        if os.name != "nt":
            import termios
            import tty
            self._fd = sys.stdin.fileno()
            self._old = termios.tcgetattr(self._fd)
            tty.setcbreak(self._fd)
        sys.stdout.write("\x1b[?1049h\x1b[?25l\x1b[2J")
        sys.stdout.flush()
        return self

    def __exit__(self, *exc):
        sys.stdout.write(C_RESET + "\x1b[?25h\x1b[?1049l")
        sys.stdout.flush()
        if self._old is not None:
            import termios
            termios.tcsetattr(self._fd, termios.TCSADRAIN, self._old)
        if self._console:
            import ctypes
            ctypes.windll.kernel32.SetConsoleMode(*self._console)
        return False


_WIN_KEYS = {"H": "up", "P": "down", "K": "left", "M": "right", "S": "delete",
             "G": "home", "O": "end", "I": "pgup", "Q": "pgdn", "R": "insert"}
_POSIX_KEYS = {b"A": "up", b"B": "down", b"C": "right", b"D": "left", b"H": "home", b"F": "end",
               b"1~": "home", b"4~": "end", b"2~": "insert", b"3~": "delete", b"5~": "pgup", b"6~": "pgdn"}


def read_key() -> str:
    """
    讀一個按鍵。回傳 "up"/"down"/"left"/"right"/"home"/"end"/"pgup"/"pgdn"/"delete"/"insert"/
    "enter"/"esc"/"backspace"/"tab"，一般字元則回傳該字元本身；不認得的按鍵回傳空字串。
    """
    if os.name == "nt":
        import msvcrt
        ch = msvcrt.getwch()
        if ch in ("\x00", "\xe0"):
            return _WIN_KEYS.get(msvcrt.getwch(), "")
        if ch in ("\r", "\n"):
            return "enter"
        if ch == "\x1b":
            return "esc"
        if ch in ("\x08", "\x7f"):
            return "backspace"
        if ch == "\t":
            return "tab"
        if ch == "\x03":
            raise KeyboardInterrupt
        if "\ud800" <= ch <= "\udbff":  # 罕用字（BMP 以外）分兩次送來，合成一個字
            low = msvcrt.getwch()
            return (ch + low).encode("utf-16", "surrogatepass").decode("utf-16", "replace")
        return ch if ch >= " " else ""

    import select
    fd = sys.stdin.fileno()
    first = os.read(fd, 1)
    if not first:
        raise KeyboardInterrupt  # 輸入結束
    c = first[0]
    if c == 0x1b:
        if not select.select([fd], [], [], 0.05)[0]:
            return "esc"
        second = os.read(fd, 1)
        if second not in (b"[", b"O"):
            return "esc"
        body = b""
        while select.select([fd], [], [], 0.05)[0]:
            ch = os.read(fd, 1)
            body += ch
            if ch.isalpha() or ch == b"~":
                break
        return _POSIX_KEYS.get(body, "")
    if c in (0x0d, 0x0a):
        return "enter"
    if c in (0x7f, 0x08):
        return "backspace"
    if c == 0x09:
        return "tab"
    if c == 0x03:
        raise KeyboardInterrupt
    if c < 0x20:
        return ""
    if c >= 0x80:  # UTF-8 多位元組字元（中文）
        need = 1 if c < 0xe0 else 2 if c < 0xf0 else 3
        data = first
        while need > 0:
            more = os.read(fd, need)
            if not more:
                break
            data += more
            need -= len(more)
        return data.decode("utf-8", errors="ignore")
    return chr(c)


def fit_head(text: str, width: int) -> str:
    """超過顯示寬度時保留開頭，結尾用 … 取代。外來文字中的控制字元一律替換，避免操控終端機。"""
    text = safe_text(text)
    if display_width(text) <= width:
        return text
    out, used = "", 0
    for c in text:
        w = display_width(c)
        if used + w > width - 1:
            break
        out += c
        used += w
    return out + "…"


def fit_tail(text: str, width: int) -> str:
    """超過顯示寬度時保留結尾（路徑最後面最重要），開頭用 … 取代。外來文字中的控制字元一律替換。"""
    text = safe_text(text)
    if display_width(text) <= width:
        return text
    out, used = "", 0
    for c in reversed(text):
        w = display_width(c)
        if used + w > width - 1:
            break
        out = c + out
        used += w
    return "…" + out


class SetupTui:
    """全螢幕設定介面。on_key() 回傳 True＝存檔並執行、False＝離開、None＝繼續。"""

    ROWS = ["掃描資料夾", "需求欄位", "一組最多幾支", "顯示前幾組", "副檔名", "輸出資料夾", "HTML 報告"]
    ACTIONS = [("r", "存檔並執行搜尋"), ("s", "存檔"), ("q", "離開")]

    def __init__(self, config_path: Path, cfg: dict, warning: str = ""):
        self.path = config_path
        self.cfg = cfg
        self.original = render_config(cfg)
        self.msg = warning
        self.screen = "main"      # main / folders / fields
        self.cur = 0
        self.top = 0              # 清單捲動位置
        self.prompt_state = None  # (標題, 內容, 提示)
        self.undo = None
        self.confirm = ""         # 需要「再按一次」確認的動作
        self.size = (80, 24)
        self._dir_cache: dict[str, tuple[float, bool]] = {}

    # ---- 狀態 -------------------------------------------------------------
    def is_dir(self, path: str) -> bool:
        """資料夾是否存在。結果快取 10 秒：離線的網路磁碟機每次檢查可能要等好幾秒，不能每按一個鍵就查一次。"""
        now = time.monotonic()
        hit = self._dir_cache.get(path)
        if hit and now - hit[0] < 10:
            return hit[1]
        try:
            ok = Path(path).is_dir()
        except (OSError, ValueError):
            ok = False
        self._dir_cache[path] = (now, ok)
        return ok

    @property
    def dirty(self) -> bool:
        return render_config(self.cfg) != self.original

    def items(self) -> list[str]:
        return self.cfg[self.screen]

    def save(self) -> bool:
        text = render_config(self.cfg)
        try:
            tomllib.loads(text)  # 存檔前自我檢查，確保寫出去的一定讀得回來
            atomic_write_text(self.path, text)
        except (OSError, UnicodeError, tomllib.TOMLDecodeError) as exc:
            self.msg = f"存檔失敗：{exc}"
            return False
        self.original = text
        self.msg = "已存檔"
        return True

    def problems(self) -> list[str]:
        out = []
        if not self.cfg["folders"]:
            out.append("還沒有設定掃描資料夾")
        if not self.cfg["fields"]:
            out.append("還沒有設定需求欄位")
        return out

    # ---- 畫面 -------------------------------------------------------------
    def draw(self) -> None:
        size = shutil.get_terminal_size((80, 24))
        W, H = max(size.columns, 40), max(size.lines, 12)
        body_h = H - 4  # 標題 2 行 + 訊息 1 行 + 提示 1 行

        def bar(text, style):
            return style + pad(fit_head(text, W), W) + C_RESET

        title = " SQL Coverage Finder  設定" + ("  [未存檔]" if self.dirty else "")
        lines = [bar(title, C_BAR), C_DIM + fit_tail(f" {os.path.abspath(self.path)}", W) + C_RESET]
        if self.screen == "main":
            body = self._main_body(W, body_h)
        elif self.screen == "browse":
            body = self._browse_body(W, body_h)
        else:
            body = self._list_body(W, body_h)
        lines += body[:body_h] + [""] * max(0, body_h - len(body))

        if self.prompt_state:
            label, buf, hint = self.prompt_state  # buf 交給 fit_tail，會先替換控制字元
            shown = fit_tail(buf, max(10, W - display_width(label) - 8))
            lines.append(f" {C_ACC}{label} >{C_RESET} {shown}{C_CURSOR} {C_RESET}")
            footer = hint
        else:
            color = C_BAD if any(k in self.msg for k in ("失敗", "無法", "請輸入", "不能")) else C_ACC
            lines.append(f" {color}{fit_head(self.msg, W - 2)}{C_RESET}" if self.msg else "")
            footer = self._footer()
        lines.append(bar(" " + footer, C_HINT))
        sys.stdout.write("\x1b[H" + "".join(line + "\x1b[K\r\n" for line in lines[:-1]) + lines[-1] + "\x1b[K\x1b[J")
        sys.stdout.flush()
        self.size = (W, H)

    def _footer(self) -> str:
        if self.screen == "main":
            return "上下鍵移動   Enter 修改   左右鍵調整數字   r 存檔並執行   s 存檔   q 離開"
        if self.screen == "browse":
            drives = "   d 切換磁碟機" if os.name == "nt" else ""
            return f"上下鍵移動   Enter 進入   空白鍵 加入   Backspace 上一層{drives}   Esc 完成"
        extra = "b 瀏覽資料夾   " if self.screen == "folders" else ""
        return f"a 新增   {extra}Enter 編輯   d 刪除   u 復原   c 清空   Esc 返回"

    def _row_value(self, i: int) -> str:
        cfg = self.cfg
        if i == 0:
            missing = sum(not self.is_dir(f) for f in cfg["folders"])
            return f"{len(cfg['folders'])} 個" + (f"（{missing} 個找不到）" if missing else "")
        if i == 1:
            return f"{len(cfg['fields'])} 個"
        if i == 2:
            return f"{cfg['max_files']}   （左右鍵 -1 / +1）"
        if i == 3:
            return f"{cfg['top']}   （左右鍵 -1 / +1）"
        if i == 4:
            return " ".join(cfg["extensions"])
        if i == 5:
            return cfg["output_dir"]
        return "開（另外產生 report.html）" if cfg["html"] else "關（只輸出 result.txt）"

    def _main_body(self, W: int, height: int) -> list[str]:
        out = [""]
        for i, label in enumerate(self.ROWS):
            sel = i == self.cur
            text = f" {'>' if sel else ' '} {i + 1}. {pad(label, 14)}"
            value = fit_tail(self._row_value(i), max(10, W - display_width(text) - 1))
            if sel:
                out.append(C_SEL + pad(text + value, W) + C_RESET)
            else:
                out.append(text + C_ACC + value + C_RESET)
        out.append("")
        for j, (key, label) in enumerate(self.ACTIONS):
            sel = len(self.ROWS) + j == self.cur
            text = f" {'>' if sel else ' '} {key}  {label}"
            out.append(C_SEL + pad(text, W) + C_RESET if sel else text)
        out.append("")
        # 預覽：目前的資料夾與欄位
        out.append(C_DIM + " 資料夾" + C_RESET)
        folders = self.cfg["folders"]
        for f in folders[:4]:
            ok = self.is_dir(f)
            out.append("   " + (fit_tail(f, W - 4) if ok else C_WARN + fit_tail(f + "  [!] 找不到", W - 4) + C_RESET))
        if len(folders) > 4:
            out.append(C_DIM + f"   …另 {len(folders) - 4} 個" + C_RESET)
        if not folders:
            out.append(C_WARN + "   尚未設定，按 1 新增" + C_RESET)
        out.append(C_DIM + " 欄位" + C_RESET)
        fields = self.cfg["fields"]
        row, rows = "  ", []
        for f in fields:
            piece = " " + fit_head(f, W - 6) + " "
            if display_width(row) + display_width(piece) + 1 > W and row.strip():
                rows.append(row)
                row = "  "
            row += piece + " "
        if row.strip():
            rows.append(row)
        room = max(1, height - len(out))
        for r in rows[:room]:
            out.append(C_ACC + r + C_RESET)
        if len(rows) > room:
            out[-1] = C_DIM + "   …（其餘欄位按 2 查看）" + C_RESET
        if not fields:
            out.append(C_WARN + "   尚未設定，按 2 新增" + C_RESET)
        return out

    def _list_body(self, W: int, height: int) -> list[str]:
        items = self.items()
        name = "掃描資料夾" if self.screen == "folders" else "需求欄位"
        hint = "   a 手動輸入，b 瀏覽磁碟挑選" if self.screen == "folders" else "   a 新增，可一次貼上多個"
        out = ["", f" {C_ACC}{name}{C_RESET}（{len(items)} 個）" + C_DIM + hint + C_RESET, ""]
        view = max(1, height - len(out))
        self.cur = min(self.cur, max(0, len(items) - 1))
        if self.cur < self.top:
            self.top = self.cur
        if self.cur >= self.top + view:
            self.top = self.cur - view + 1
        if not items:
            out.append(C_DIM + "   （空的，按 a 新增）" + C_RESET)
        for i in range(self.top, min(len(items), self.top + view)):
            sel = i == self.cur
            text = f" {'>' if sel else ' '} {i + 1:>3}. "
            item = items[i]
            warn = self.screen == "folders" and not self.is_dir(item)
            tail = "  [!] 找不到" if warn else ""
            shown = fit_tail(item, max(10, W - display_width(text) - display_width(tail) - 1)) + tail
            if sel:
                out.append(C_SEL + pad(text + shown, W) + C_RESET)
            else:
                out.append(text + (C_WARN if warn else "") + shown + C_RESET)
        return out

    # ---- 輸入 -------------------------------------------------------------
    def prompt(self, label: str, initial: str = "", hint: str = "") -> str | None:
        """單行文字輸入（可直接貼上）。Enter 確定，Esc 取消回傳 None。"""
        buf = initial
        hint = hint or "Enter 確定   Esc 取消"
        while True:
            self.prompt_state = (label, buf, hint)
            self.draw()
            key = read_key()
            if key == "enter":
                self.prompt_state = None
                return buf
            if key == "esc":
                self.prompt_state = None
                return None
            if key == "backspace":
                buf = buf[:-1]
            elif len(key) == 1 and key.isprintable():
                buf += key

    def ask_int(self, label: str, current: int, maximum: int | None = None) -> int:
        text = self.prompt(label, str(current))
        if text is None or not text.strip():
            return current
        if text.strip().isdigit() and 1 <= int(text) <= (maximum or int(text)):
            return int(text)
        self.msg = f"請輸入 1～{maximum} 的整數" if maximum else "請輸入 ≥ 1 的整數"
        return current

    def add_items(self) -> None:
        """連續新增：Enter 加入一筆並繼續，Esc 完成（貼上多行也能一次加入）。"""
        is_folder = self.screen == "folders"
        items = self.items()
        label = "新增資料夾" if is_folder else "新增欄位"
        hint = "Enter 加入   Esc 完成" + ("" if is_folder else "   可用逗號或頓號分隔多個")
        total_added = total_dup = 0
        while True:
            text = self.prompt(label, "", hint)
            if text is None:
                break
            new = [clean_item(text).strip("\"'")] if is_folder else split_items(text)
            for n in new:
                if not n:
                    continue
                if any(n.casefold() == x.casefold() for x in items):
                    total_dup += 1
                else:
                    items.append(n)
                    total_added += 1
            self.cur = max(0, len(items) - 1)
            self.msg = f"已新增 {total_added} 個" + (f"，{total_dup} 個重複略過" if total_dup else "")

    # ---- 按鍵 -------------------------------------------------------------
    def on_key(self, key: str):
        if self.screen == "main":
            return self._key_main(key)
        if self.screen == "browse":
            self._key_browse(key)
        else:
            self._key_list(key)
        return None

    def _key_main(self, key: str):
        n = len(self.ROWS) + len(self.ACTIONS)
        if key not in ("q", "esc"):
            self.confirm = ""
        if key in ("up", "k"):
            self.cur = (self.cur - 1) % n
        elif key in ("down", "j", "tab"):
            self.cur = (self.cur + 1) % n
        elif key == "home":
            self.cur = 0
        elif key == "end":
            self.cur = n - 1
        elif key.isdigit() and 1 <= int(key) <= len(self.ROWS):
            self.cur = int(key) - 1
            return self._activate()
        elif key in ("left", "right", "-", "+", "="):
            step = 1 if key in ("right", "+", "=") else -1
            if self.cur in (2, 3):
                name = "max_files" if self.cur == 2 else "top"
                self.cfg[name] = max(1, self.cfg[name] + step)
                if name == "top":
                    self.cfg[name] = min(MAX_TOP, self.cfg[name])
            elif self.cur == 6:
                self.cfg["html"] = not self.cfg["html"]
        elif key in ("enter", " "):
            return self._activate()
        elif key == "s":
            self.save()
        elif key == "r":
            return self._save_and_run()
        elif key in ("q", "esc"):
            return self._quit()
        return None

    def _save_and_run(self):
        issues = self.problems()
        if issues:
            self.msg = "無法執行：" + "、".join(issues)
            return None
        return True if self.save() else None

    def _quit(self):
        if self.dirty and self.confirm != "quit":
            self.confirm = "quit"
            self.msg = "有未存檔的修改。再按一次 q 直接離開，或按 s 存檔、r 存檔並執行。"
            return None
        return False

    def _activate(self):
        i = self.cur
        if i in (0, 1):
            self.screen = "folders" if i == 0 else "fields"
            self.cur = self.top = 0
            self.msg = ""
        elif i == 2:
            self.cfg["max_files"] = self.ask_int("一組最多幾支檔案", self.cfg["max_files"])
        elif i == 3:
            self.cfg["top"] = self.ask_int("顯示前幾組結果", self.cfg["top"], MAX_TOP)
        elif i == 4:
            text = self.prompt("副檔名（空白或逗號分隔）", " ".join(self.cfg["extensions"]))
            exts = [("." + e.lstrip("*.")).lower() for e in re.split(r"[,\s，、]+", text or "") if e.lstrip("*.")]
            if exts:
                self.cfg["extensions"] = list(dict.fromkeys(exts))
        elif i == 5:
            text = self.prompt("輸出資料夾", self.cfg["output_dir"])
            if text is not None and clean_item(text):
                self.cfg["output_dir"] = clean_item(text).strip("\"'")
        elif i == 6:
            self.cfg["html"] = not self.cfg["html"]
        elif i == 7:
            return self._save_and_run()
        elif i == 8:
            self.save()
        else:
            return self._quit()
        return None

    # ---- 資料夾瀏覽器：用方向鍵逛磁碟，空白鍵加入，不用手打路徑 -----------------
    def start_browse(self) -> None:
        items = self.cfg["folders"]
        start = next((f for f in reversed(items) if self.is_dir(f)), "")
        self.browse_path = os.path.abspath(start or os.getcwd())
        self.screen = "browse"
        self._browse_reload()
        self.msg = "移到想要的資料夾按空白鍵加入；Enter 進入下一層"

    def _browse_reload(self) -> None:
        """重新列出目前位置的子資料夾。browse_path 為空字串代表「磁碟機清單」（只有 Windows）。"""
        self.browse_cur = self.browse_top = 0
        entries: list[tuple[str, str]] = []  # (顯示名稱, 完整路徑)
        if self.browse_path == "":
            for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
                drive = f"{letter}:\\"
                if os.path.exists(drive):
                    entries.append((drive, drive))
        else:
            try:
                with os.scandir(self.browse_path) as it:
                    names = sorted((e.name for e in it if e.is_dir(follow_symlinks=True)), key=str.casefold)
            except OSError as exc:
                names = []
                self.msg = f"無法開啟：{exc.strerror or exc}"
            entries = [(n, os.path.join(self.browse_path, n)) for n in names]
        self.browse_entries = [("..  （上一層）", "..")] + entries

    def _browse_up(self) -> None:
        parent = os.path.dirname(self.browse_path.rstrip("\\/")) if self.browse_path else ""
        if self.browse_path and (not parent or parent == self.browse_path):
            # 已在最上層：Windows 回到磁碟機清單，Unix 停在根目錄
            if os.name != "nt":
                return
            parent = ""
        came_from = os.path.basename(self.browse_path.rstrip("\\/")) or self.browse_path
        self.browse_path = parent
        self._browse_reload()
        for i, (label, _full) in enumerate(self.browse_entries):
            if label.rstrip("\\/").casefold() == came_from.rstrip("\\/").casefold():
                self.browse_cur = i
                break

    def _browse_body(self, W: int, height: int) -> list[str]:
        shown_path = self.browse_path or "（磁碟機）"
        out = ["", f" {C_ACC}瀏覽資料夾{C_RESET}  " + fit_tail(shown_path, W - 16),
               C_DIM + f" 已加入 {len(self.cfg['folders'])} 個；空白鍵加入反白的資料夾（選「..」則加入目前這一層）" + C_RESET, ""]
        view = max(1, height - len(out))
        entries = self.browse_entries
        self.browse_cur = min(self.browse_cur, len(entries) - 1)
        if self.browse_cur < self.browse_top:
            self.browse_top = self.browse_cur
        if self.browse_cur >= self.browse_top + view:
            self.browse_top = self.browse_cur - view + 1
        added = {os.path.normcase(os.path.abspath(f)) for f in self.cfg["folders"]}
        for i in range(self.browse_top, min(len(entries), self.browse_top + view)):
            label, full = entries[i]
            sel = i == self.browse_cur
            mark = "  [已加入]" if full != ".." and os.path.normcase(os.path.abspath(full)) in added else ""
            text = f" {'>' if sel else ' '} "
            shown = fit_head(label, max(10, W - display_width(text) - display_width(mark) - 1))
            if sel:
                out.append(C_SEL + pad(text + shown + mark, W) + C_RESET)
            else:
                out.append(text + shown + (C_ACC + mark + C_RESET if mark else ""))
        if len(entries) == 1:
            out.append(C_DIM + "   （沒有子資料夾）" + C_RESET)
        return out

    def _key_browse(self, key: str) -> None:
        entries = self.browse_entries
        if key in ("up", "k"):
            self.browse_cur = max(0, self.browse_cur - 1)
        elif key in ("down", "j"):
            self.browse_cur = min(len(entries) - 1, self.browse_cur + 1)
        elif key == "pgup":
            self.browse_cur = max(0, self.browse_cur - 10)
        elif key == "pgdn":
            self.browse_cur = min(len(entries) - 1, self.browse_cur + 10)
        elif key == "home":
            self.browse_cur = 0
        elif key == "end":
            self.browse_cur = len(entries) - 1
        elif key in ("enter", "right"):
            full = entries[self.browse_cur][1]
            if full == "..":
                self._browse_up()
            else:
                self.browse_path = full
                self.msg = ""
                self._browse_reload()
        elif key in ("backspace", "left"):
            self._browse_up()
        elif key == "d" and os.name == "nt":
            self.browse_path = ""
            self._browse_reload()
        elif key in (" ", "a"):
            full = entries[self.browse_cur][1]
            target = self.browse_path if full == ".." else full
            if not target:
                self.msg = "請先進入一個磁碟機，再加入資料夾"
                return
            items = self.cfg["folders"]
            norm = os.path.normcase(os.path.abspath(target))
            if any(os.path.normcase(os.path.abspath(f)) == norm for f in items):
                self.msg = f"已經加入過了：{target}"
            else:
                items.append(os.path.abspath(target))
                self.msg = f"已加入：{os.path.abspath(target)}（共 {len(items)} 個）"
        elif key in ("esc", "q"):
            self.screen = "folders"
            self.cur = max(0, len(self.cfg["folders"]) - 1)
            self.top = 0
            self.msg = ""

    def _key_list(self, key: str) -> None:
        items = self.items()
        if key != "c":
            self.confirm = ""
        if key in ("up", "k"):
            self.cur = max(0, self.cur - 1)
        elif key in ("down", "j"):
            self.cur = min(len(items) - 1, self.cur + 1)
        elif key == "pgup":
            self.cur = max(0, self.cur - 10)
        elif key == "pgdn":
            self.cur = max(0, min(len(items) - 1, self.cur + 10))
        elif key == "home":
            self.cur = 0
        elif key == "end":
            self.cur = max(0, len(items) - 1)
        elif key in ("a", "insert"):
            self.add_items()
        elif key == "b" and self.screen == "folders":
            self.start_browse()
        elif key in ("enter", "e") and items:
            new = self.prompt("編輯", items[self.cur])
            new = clean_item(new or "").strip("\"'") if self.screen == "folders" else clean_item(new or "")
            if new:
                if any(new.casefold() == x.casefold() for j, x in enumerate(items) if j != self.cur):
                    self.msg = "不能和其他項目重複"
                else:
                    items[self.cur] = new
        elif key in ("d", "delete") and items:
            self.undo = (self.screen, list(items))
            self.msg = f"已刪除：{items.pop(self.cur)}（按 u 復原）"
        elif key == "u" and self.undo:
            name, old = self.undo
            self.cfg[name][:] = old
            self.undo = None
            self.msg = "已復原"
        elif key == "c" and items:
            if self.confirm == "clear":
                self.undo = (self.screen, list(items))
                items.clear()
                self.confirm = ""
                self.msg = "已清空（按 u 復原）"
            else:
                self.confirm = "clear"
                self.msg = f"再按一次 c 清空全部 {len(items)} 個"
        elif key in ("esc", "q", "left"):
            self.cur = {"folders": 0, "fields": 1}[self.screen]
            self.screen = "main"
            self.msg = ""

    def run(self):
        while True:
            self.draw()
            result = self.on_key(read_key())
            if result is not None:
                return result


def setup_tui(config_path: Path) -> bool | None:
    """啟動全螢幕設定介面。終端機無法初始化時回傳 None（呼叫端改用文字選單）。"""
    cfg, warning = _load_setup_config(config_path)
    app = SetupTui(config_path, cfg, warning)
    term = _TuiTerminal()
    try:
        term.__enter__()
    except Exception:
        return None
    try:
        return app.run()
    finally:
        term.__exit__(None, None, None)


def run_setup(config_path: Path) -> bool:
    """有互動式終端機就用全螢幕介面，否則（或初始化失敗）用文字選單。回傳 True＝存檔後要執行搜尋。"""
    if sys.stdin.isatty() and sys.stdout.isatty():
        result = setup_tui(config_path)
        if result is not None:
            return result
    return setup_menu(config_path)


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="找出最少幾支 SQL/TXT 檔案可以涵蓋指定的全部欄位。"
                    "設定優先順序：命令列參數 > 設定檔 > 預設值。")
    parser.add_argument("--config", help=f"TOML 設定檔，預設讀取 {CONFIG_FILE}（存在時）")
    parser.add_argument("--max-files", type=int, help="最大組合檔案數，預設 5")
    parser.add_argument("--top", type=int, help="顯示前幾組結果，預設 5")
    parser.add_argument("--output-dir", help="result.txt 與 report.html 的存放資料夾，預設目前目錄")
    parser.add_argument("--html", dest="html", action="store_true", default=None, help="另外產生 report.html（預設只產生 result.txt）")
    parser.add_argument("--no-html", dest="html", action="store_false", help="不產生 report.html")
    parser.add_argument("--open", action="store_true", help="產生 report.html 後自動用瀏覽器開啟（run.bat 預設會加）")
    parser.add_argument("--setup", action="store_true", help="開啟互動式設定介面（全螢幕；不是終端機時改用文字選單）編輯設定檔，setup.bat 會用")
    return parser.parse_args(argv)


def resolve_settings(args) -> dict:
    """合併命令列、設定檔與預設值，回傳最終設定。錯誤時丟出 ConfigError。"""
    config: dict = {}
    config_path = Path(args.config) if args.config else Path(CONFIG_FILE)
    if args.config and not config_path.is_file():
        raise ConfigError(f"找不到設定檔：{config_path}")
    if config_path.is_file():
        try:
            config = load_config(config_path)
        except (OSError, UnicodeDecodeError) as exc:
            raise ConfigError(f"無法讀取設定檔：{exc}") from exc
        config["_path"] = str(config_path.resolve())

    folders = config.get("folders")
    fields = config.get("fields")
    if not folders:
        raise ConfigError(f"沒有指定資料夾：請在 {CONFIG_FILE} 的 folders 填入資料夾。")
    fields = normalize_fields(fields or [])
    if not fields:
        raise ConfigError(f"需求欄位為空：請在 {CONFIG_FILE} 的 fields 填入欄位。")

    max_files = args.max_files if args.max_files is not None else (config.get("max_files") or 5)
    top = args.top if args.top is not None else (config.get("top") or 5)
    if max_files < 1 or top < 1:
        raise ConfigError("--max-files 與 --top 必須 ≥ 1")
    if top > MAX_TOP:
        # 上限避免誤打成很大的數字時，搜尋無法剪枝、報告動輒上百 MB
        raise ConfigError(f"top 最多 {MAX_TOP}（目前 {top}）")

    extensions = config.get("extensions") or sorted(SCAN_SUFFIXES)
    # 接受 ".sql"、"sql"、"*.sql" 三種寫法
    suffixes = {("." + e.lstrip("*.")).lower() for e in extensions if e.lstrip("*.")}
    output_dir = Path(args.output_dir or config.get("output_dir") or ".")
    # 預設只輸出 result.txt；html = true（或 --html）才產生 report.html
    html_on = args.html if args.html is not None else bool(config.get("html"))
    open_report = html_on and args.open

    return {
        "config_path": config.get("_path"),
        "folders": folders, "fields": fields, "max_files": max_files, "top": top,
        "suffixes": suffixes, "output_dir": output_dir, "html": html_on, "open_report": open_report,
    }


def main(argv=None) -> int:
    # 輸出導向檔案時，Windows 會用 cp950 編碼；遇到 cp950 沒有的字以 ? 取代，避免程式中斷
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except AttributeError:
            pass

    args = parse_args(argv)
    if args.setup:
        try:
            run_now = run_setup(Path(args.config or CONFIG_FILE))
        except KeyboardInterrupt:
            print("\n已離開設定選單。")
            return 0
        if not run_now:
            return 0
        print()
    try:
        settings = resolve_settings(args)
    except ConfigError as exc:
        print(f"錯誤：{safe_text(exc)}", file=sys.stderr)
        return 2

    folders, fields = settings["folders"], settings["fields"]
    max_files, top = settings["max_files"], settings["top"]
    if settings["config_path"]:
        print(f"設定檔：{safe_text(settings['config_path'])}")

    started = time.perf_counter()
    matcher = FieldMatcher(fields)
    scanned, hits, warnings, errors = scan(folders, matcher, settings["suffixes"])

    # 相同覆蓋集合的檔案合併成一組，搜尋時只算一次，但保留所有路徑
    groups: dict[int, list[str]] = defaultdict(list)
    for path, mask in hits.items():
        groups[mask].append(path)

    search = search_best_combos(groups, max_files, top)
    elapsed = time.perf_counter() - started

    # 以下只用於顯示：檔名、路徑、欄位中的控制字元與異常字元先替換掉，
    # 避免操控終端機畫面（ESC 序列）、打亂報告版面（換行），或寫檔時因無法編碼而當掉。
    fields_d = [safe_text(f) for f in fields]
    groups_d = {m: [safe_text(p) for p in ps] for m, ps in groups.items()}
    warnings_d = [safe_text(w) for w in warnings]
    errors_d = [(safe_text(p), safe_text(r)) for p, r in errors]
    folders_d = [safe_text(f) for f in folders]
    report = build_report(fields_d, scanned, hits, groups_d, warnings_d, errors_d, search, max_files)
    print(report, end="")

    out_dir = settings["output_dir"]
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        print(f"\n⚠ 無法建立輸出資料夾 {safe_text(out_dir)}：{safe_text(exc)}", file=sys.stderr)
    result_path = out_dir / RESULT_FILE
    report_path = out_dir / REPORT_FILE
    try:
        # utf-8-sig：用記事本開啟中文也不會亂碼
        result_path.write_text(report, encoding="utf-8-sig", errors="replace")
        print(f"\n結果已寫入：{safe_text(os.path.abspath(result_path))}")
    except OSError as exc:
        print(f"\n⚠ 無法寫入 {safe_text(result_path)}：{safe_text(exc)}", file=sys.stderr)
    if not settings["html"]:
        return 0
    try:
        page = build_html(fields_d, scanned, hits, groups_d, warnings_d, errors_d, search, max_files, top, elapsed, folders_d)
        report_path.write_text(page, encoding="utf-8", errors="replace")
        print(f"HTML 報告：{safe_text(os.path.abspath(report_path))}")
        if settings["open_report"]:
            webbrowser.open(Path(os.path.abspath(report_path)).as_uri())
    except OSError as exc:
        print(f"⚠ 無法寫入 {safe_text(report_path)}：{safe_text(exc)}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
