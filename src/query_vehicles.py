#!/usr/bin/env python3
# =============================================================================
#  設定區（修改這裡即可）
# =============================================================================
INPUT_FILE  = "G_2026-08-01.csv"  # 只填檔名，檔案需放在 input/ 資料夾
# OUTPUT_FILE 會自動命名為「原檔名_result.csv」，不需手動設定
PLATE_COL   = "Final_License_Plate_Number"      # Excel/CSV 中車牌所在欄位名稱（txt 模式忽略）
DELAY_SEC   = 2.0                      # 每筆查詢平均間隔秒數（每個 thread 各自等待，實際會在 ±30% 內隨機抖動）
THREADS     = 5                        # 平行查詢數量（建議 3~5，過高有被封風險）
RETRY_COUNT           = 2              # 單筆查詢失敗時的自動重試次數（不含首次嘗試）
BACKOFF_THRESHOLD     = 10              # 單一 thread 連續失敗達此次數，視為可能被限流/封鎖
BACKOFF_COOLDOWN_SEC  = 30             # 觸發降速時，額外暫停的冷卻秒數
# =============================================================================

import csv, sys, os, time, re, math, random, threading, json
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, wait as wait_futures
import pandas as pd
from playwright.sync_api import sync_playwright
from playwright_stealth import Stealth

# 強制 stdout 每行即時輸出（不管是不是接到真的終端機，都不會被緩衝卡住不顯示）；
# 並固定用 UTF-8：輸出被導向檔案/管線時 Windows 預設是 cp950，印 emoji（✅⚠️）會直接崩潰
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", line_buffering=True, write_through=True)

# 專案根目錄（src/ 的上層）
BASE_DIR   = Path(__file__).parent.parent
INPUT_DIR  = BASE_DIR / "input"
OUTPUT_DIR = BASE_DIR / "output"
TEMP_DIR   = BASE_DIR / "temp"
LOG_DIR    = BASE_DIR / "logs"


# ---------------------------------------------------------------------------
# 1. 檔案讀取器
# ---------------------------------------------------------------------------
class FileReader:
    """自動依副檔名讀取 txt / csv / xlsx / xls，統一回傳 (records, original_cols)"""

    def __init__(self, filepath: str, plate_col: str):
        self.path      = Path(filepath)
        self.plate_col = plate_col

    def read(self) -> tuple:
        suffix = self.path.suffix.lower()
        if suffix == ".txt":
            return self._read_txt()
        elif suffix == ".csv":
            return self._read_csv()
        elif suffix in (".xlsx", ".xls"):
            return self._read_excel()
        else:
            raise ValueError(f"不支援的檔案格式：{suffix}（支援 .txt / .csv / .xlsx / .xls）")

    def _read_txt(self) -> tuple:
        plates = []
        for enc in ("utf-8-sig", "utf-16", "utf-8", "cp950"):
            try:
                with open(self.path, encoding=enc) as f:
                    plates = [l.strip() for l in f if l.strip() and not l.startswith("#")]
                break
            except (UnicodeDecodeError, UnicodeError):
                continue
        records = [{self.plate_col: p} for p in plates]
        return records, [self.plate_col]

    def _read_csv(self) -> tuple:
        df = pd.read_csv(self.path, dtype=str, keep_default_na=False).fillna("")
        return df.to_dict(orient="records"), list(df.columns)

    def _read_excel(self) -> tuple:
        df = pd.read_excel(self.path, dtype=str, keep_default_na=False).fillna("")
        return df.to_dict(orient="records"), list(df.columns)


# ---------------------------------------------------------------------------
# 2. 車型分類器
# ---------------------------------------------------------------------------
class VehicleClassifier:
    """根據車型名稱判斷是否為二/三輪車"""

    FOUR_WHEEL_KEYWORDS = [
        "bus", "truck", "lorry", "tractor", "tanker", "tipper",
        "ambulance", "suv", "sedan", "hatchback", "mpv", "muv",
        "minivan", "minibus", "tempo traveller",
        "maruti", "hyundai", "tata indica", "tata nexon", "tata safari",
        "mahindra xuv", "mahindra bolero", "mahindra scorpio", "mahindra thar",
        "toyota", "honda city", "honda jazz", "honda amaze", "honda wrv",
        "ford", "renault", "nissan", "volkswagen", "skoda", "kia",
        "jeep", "mg ", "bmw", "mercedes", "audi", "volvo", "scania",
        "ashok leyland", "eicher", "bharatbenz", "isuzu",
        "force traveller", "force gurkha",
        "lmv", "hmv", "hgmv", "hpmv",
    ]

    # 需要 word-boundary 比對（避免 car 誤中 cargo/carrier）
    FOUR_WHEEL_EXACT_WORDS = [r"\bcar\b", r"\bvan\b"]

    TWO_THREE_WHEEL_KEYWORDS = [
        "bajaj", "tvs", "royal enfield", "piaggio", "ape",
        "hero", "honda activa", "honda dio", "honda shine", "honda cb",
        "honda sp", "honda unicorn", "honda hornet", "honda livo",
        "yamaha", "suzuki access", "suzuki gixxer", "suzuki burgman",
        "atul", "mahindra treo", "mahindra e-alfa", "mahindra alfa",
        "kranti automobiles", "mahindra last mile",
        "yatri", "hiload", "gmw", "euler", "lohia", "saarthi",
        "e-trio", "etrio", "omega seiki", "terra motors",
        "kinetic green", "jitendra ev", "dilli electric", "wardwizard",
        "maxima cargo", "maxima c2c",
        "re cargo", "re compact",
        "passenger carrier", "goods carrier", "cargo carrier",
        "e loader", "e-loader", "e cargo", "e-cargo",
        "electric loader", "electric cargo", "electric rickshaw",
        "last mile",
        "scooter", "moped", "motorcycle", "motor cycle",
        "three wheeler", "3 wheeler", "threewheeler",
        "two wheeler", "2 wheeler", "twowheeler",
        "e-rickshaw", "erickshaw", "auto rickshaw", "autorickshaw",
        "rickshaw", "tuk",
    ]

    def classify(self, model_text: str) -> str:
        if not model_text:
            return "無資料"
        t = model_text.lower()

        # 先判二/三輪（優先），避免 "bajaj cargo" 被 "car" 誤攔
        for kw in self.TWO_THREE_WHEEL_KEYWORDS:
            if kw in t:
                return "是"

        for kw in self.FOUR_WHEEL_KEYWORDS:
            if kw in t:
                return "否"

        for pattern in self.FOUR_WHEEL_EXACT_WORDS:
            if re.search(pattern, t):
                return "否"

        return "否"


# ---------------------------------------------------------------------------
# 3. 頁面解析器
# ---------------------------------------------------------------------------
class PageParser:
    """從 vehicleinfo.app 頁面文字中解析車型名稱"""

    def extract_model(self, content: str, plate: str) -> str:
        lines = [l.strip() for l in content.split("\n") if l.strip()]

        # 找第二次出現車號的位置，下一行即車型
        count = 0
        for j, line in enumerate(lines):
            if line.upper() == plate.upper():
                count += 1
                if count == 2:
                    if j + 1 < len(lines):
                        candidate = lines[j + 1]
                        if not re.match(r'^[A-Z\*\s]{1,5}$', candidate):
                            return candidate

        # 備用：第一次出現後跳過 "Change" 那行
        for j, line in enumerate(lines):
            if line.upper() == plate.upper():
                for k in range(j + 1, min(j + 5, len(lines))):
                    if lines[k].upper() not in ("CHANGE", plate.upper()):
                        if re.search(r'[A-Z]{2,}', lines[k]):
                            return lines[k]
                break
        return ""


# ---------------------------------------------------------------------------
# 4. 查詢主程式
# ---------------------------------------------------------------------------
class LoginRequiredError(Exception):
    """查詢頁被導向登入頁（網站改版或要求登入），繼續查只會得到假的「無資料」。"""


class VehicleQueryRunner:
    """整合讀檔、查詢、分類、寫出的主控制器"""

    def __init__(self, input_file: str, plate_col: str, delay_sec: float, threads: int = 3,
                 retry_count: int = RETRY_COUNT, backoff_threshold: int = BACKOFF_THRESHOLD,
                 backoff_cooldown_sec: float = BACKOFF_COOLDOWN_SEC):
        self.input_file  = input_file
        self.plate_col   = plate_col
        self.delay_sec   = delay_sec
        self.threads     = threads
        self.retry_count           = retry_count
        self.backoff_threshold     = backoff_threshold
        self.backoff_cooldown_sec  = backoff_cooldown_sec
        self.classifier  = VehicleClassifier()
        self.parser      = PageParser()
        src = Path(input_file)
        self.input_path  = INPUT_DIR / src.name
        OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        TEMP_DIR.mkdir(parents=True, exist_ok=True)
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        self.output_file, self.checkpoint_file, self.log_file = self._resolve_run_paths(src.stem)

    def _resolve_run_paths(self, stem: str) -> tuple:
        """決定本次執行要用的 output / checkpoint / log 檔名。

        若已有對應的 checkpoint，代表是「續跑」未完成的進度，沿用原檔名（讓
        run() 依 checkpoint 內容續查、續寫，log 也接著 append）。若沒有
        checkpoint 但 output 檔已存在（代表上一輪已完成或曾中途被清掉進度
        記錄），視為「全新一輪」，自動加上流水號（_result_2.csv、
        _checkpoint_2.json、_query_2.log...），避免直接覆寫舊結果。
        """
        checkpoint_path = TEMP_DIR / f"{stem}_checkpoint.json"
        output_path     = OUTPUT_DIR / f"{stem}_result.csv"
        log_path        = LOG_DIR / f"{stem}_query.log"
        if checkpoint_path.exists():
            return str(output_path), str(checkpoint_path), str(log_path)

        n = 2
        while output_path.exists() or checkpoint_path.exists():
            output_path     = OUTPUT_DIR / f"{stem}_result_{n}.csv"
            checkpoint_path = TEMP_DIR   / f"{stem}_checkpoint_{n}.json"
            log_path        = LOG_DIR    / f"{stem}_query_{n}.log"
            n += 1
        return str(output_path), str(checkpoint_path), str(log_path)

    # 無效車牌判斷（防呆）
    INVALID_PLATES = {"", "0", "00", "000", "0000", "00000", "000000", "null", "none", "nan", "n/a", "-"}

    def _is_invalid_plate(self, plate: str) -> bool:
        return plate.lower() in self.INVALID_PLATES or not re.search(r'[A-Z0-9]', plate, re.I)

    def run(self):
        start_time = time.time()
        reader = FileReader(str(self.input_path), self.plate_col)
        records, original_cols = reader.read()

        # 將 vehicle_model、is_target 插入 PLATE_COL 欄位正後方
        plate_idx   = original_cols.index(self.plate_col) if self.plate_col in original_cols else len(original_cols) - 1
        output_cols = original_cols[:plate_idx+1] + ["vehicle_model", "is_target"] + original_cols[plate_idx+1:]

        total = len(records)
        plate_keys = [str(r.get(self.plate_col, "")).strip().upper().replace(" ", "") for r in records]
        plate_to_record_indexes = {}
        for idx, plate in enumerate(plate_keys):
            if not self._is_invalid_plate(plate):
                plate_to_record_indexes.setdefault(plate, []).append(idx)

        # ── 方案 C：先對有效車牌去重，只查不重複的 ──
        unique_plates = []
        seen = set()
        for r in records:
            p = str(r.get(self.plate_col, "")).strip().upper().replace(" ", "")
            if not self._is_invalid_plate(p) and p not in seen:
                seen.add(p)
                unique_plates.append(p)

        valid_count = sum(
            1 for r in records
            if not self._is_invalid_plate(str(r.get(self.plate_col, "")).strip().upper().replace(" ", ""))
        )
        skipped    = total - valid_count
        duplicates = valid_count - len(unique_plates)
        print(f"讀取檔案：{self.input_path}")
        print(f"總筆數：{total}  │  無效/跳過：{skipped}  │  重複車牌：{duplicates}  │  不重複車牌：{len(unique_plates)}")
        print(f"預估查詢時間：約 {len(unique_plates) * self.delay_sec / 60:.0f} 分鐘\n")

        # 查詢唯一車牌，結果存入 cache（多 thread 平行）
        cache: dict[str, tuple[str, str]] = {}  # plate -> (vehicle_model, is_target)
        lock    = threading.Lock()
        write_lock = threading.Lock()
        counter = [0]  # 用 list 讓 thread 可以共享計數
        written_indexes = set()

        # 若有進度記錄，載入並過濾已查詢的車牌
        if Path(self.checkpoint_file).exists():
            try:
                with open(self.checkpoint_file, encoding="utf-8") as f:
                    saved = json.load(f)
                cache.update({k: tuple(v) for k, v in saved.items()})
                resumed = len(cache)
                unique_plates = [p for p in unique_plates if p not in cache]
                print(f"找到進度記錄，已恢復 {resumed} 筆，剩餘 {len(unique_plates)} 筆待查詢。\n")
            except Exception as e:
                print(f"進度記錄讀取失敗（{e}），從頭開始查詢。\n")

        # 初始化結果檔（先寫表頭），並先寫出「目前可確定」的資料
        self._init_output_file(output_cols)
        initial_rows = []
        for idx, record in enumerate(records):
            plate = plate_keys[idx]
            if self._is_invalid_plate(plate):
                row = {**record, "vehicle_model": "", "is_target": "車牌無效"}
            elif plate in cache:
                model, result = cache[plate]
                row = {**record, "vehicle_model": model, "is_target": result}
            else:
                continue
            initial_rows.append(row)
            written_indexes.add(idx)
        if initial_rows:
            self._append_rows(initial_rows, output_cols)

        # 將車牌平均分配給各 thread
        n = self.threads
        stop_event = threading.Event()
        self.login_required = threading.Event()
        interrupted = False
        if unique_plates:
            chunk_size = math.ceil(len(unique_plates) / n)
            chunks = [unique_plates[i:i+chunk_size] for i in range(0, len(unique_plates), chunk_size)]
            print(f"啟動 {len(chunks)} 個平行查詢 thread...")
            print("（可隨時按 Ctrl+C 安全中斷：會等目前查詢中的那幾筆完成即可停止，"
                  "已存的進度不會遺失，之後重跑同一個檔案會自動接著查。）\n")
            with ThreadPoolExecutor(max_workers=len(chunks)) as executor:
                futures = [
                    executor.submit(
                        self._worker,
                        chunk,
                        records,
                        output_cols,
                        plate_to_record_indexes,
                        written_indexes,
                        cache,
                        lock,
                        write_lock,
                        counter,
                        len(unique_plates),
                        stop_event,
                    )
                    for chunk in chunks
                ]
                try:
                    # 用「短 timeout 輪詢」取代無限期阻塞的 f.result()：
                    # Windows 上，主執行緒卡在無 timeout 的阻塞等待時，Ctrl+C 往往要很久
                    # 才會被偵測到（甚至偵測不到）。每 1 秒醒來檢查一次，才能讓
                    # KeyboardInterrupt 即時被拋出、印出提示。
                    while True:
                        _, not_done = wait_futures(futures, timeout=1.0)
                        if not not_done:
                            break
                    for f in futures:
                        f.result()  # 全部完成後取值，若 thread 內有未預期例外會在此重新拋出
                except KeyboardInterrupt:
                    interrupted = True
                    print("\n\n收到中斷指令 (Ctrl+C)，正在安全停止所有查詢 thread（最多等目前這一筆查完，請稍候）...")
                    stop_event.set()

                    # Windows 按 Ctrl+C 時，訊號會直接同時發給整個主控台的子程序群組，
                    # 包含 Playwright 背後的瀏覽器/driver 程序；它們可能因此卡在半掛掉、
                    # 沒回應的狀態，導致 thread 永遠等不到收尾。所以這裡改成有上限的等待，
                    # 超過時間就直接強制結束，不要讓終端機真的卡死。
                    FORCE_EXIT_TIMEOUT_SEC = 40
                    shutdown_start = time.time()
                    stuck = False
                    while True:
                        _, not_done = wait_futures(futures, timeout=1.0)
                        if not not_done:
                            break
                        if time.time() - shutdown_start > FORCE_EXIT_TIMEOUT_SEC:
                            stuck = True
                            break

                    if stuck:
                        print(f"\n⚠️ 已等待超過 {FORCE_EXIT_TIMEOUT_SEC} 秒仍有查詢 thread 沒有回應"
                              "（常見原因：Windows 的 Ctrl+C 會把中斷訊號直接發給背景瀏覽器程序，"
                              "使它卡在無法回應的狀態）。")
                        print("目前為止的查詢結果都已安全存檔，直接強制結束程式；"
                              "若工作管理員裡還看得到殘留的 chrome/node 背景程序，可以手動關掉它們，不影響已存的資料。")
                        sys.stdout.flush()
                        os._exit(1)

                    for f in futures:
                        try:
                            f.result()
                        except Exception:
                            pass
                    print("已安全停止，目前為止的查詢結果都已存檔（output/checkpoint/log 皆已落盤）。")
                    print("之後重跑同一個檔案會自動從中斷處繼續，不會重查也不會遺漏。")
        else:
            print("所有車牌均已從進度記錄恢復，跳過查詢階段。\n")

        if self.login_required.is_set():
            print("\n" + "=" * 50)
            print("⛔ 查詢頁被導向 vehicleinfo.app 的登入頁（/garage/），已停止所有查詢。")
            print("   網站目前要求登入才能查 RC 資料，繼續跑只會把每筆都誤判成「無資料」。")
            if Path(self.checkpoint_file).exists():
                print("   被擋下的車牌沒有寫入結果，進度記錄已保留；問題排除後重跑同一個檔案即可接續。")
                print(f"   已完成的部分結果：{self.output_file}")
            else:
                print("   沒有任何車牌查詢成功，結果檔只有表頭，可直接刪除：")
                print(f"   {self.output_file}")
            return

        if interrupted:
            return

        # 補寫尚未落盤的列（理論上不多，保險補齊）
        final_rows = []
        for idx, record in enumerate(records):
            if idx in written_indexes:
                continue
            plate = plate_keys[idx]
            if self._is_invalid_plate(plate):
                model, result = "", "車牌無效"
            else:
                model, result = cache.get(plate, ("", "查詢失敗"))
            final_rows.append({**record, "vehicle_model": model, "is_target": result})
            written_indexes.add(idx)
        if final_rows:
            self._append_rows(final_rows, output_cols)

        self._print_summary(start_time)

        # 全部完成，清除進度記錄
        if Path(self.checkpoint_file).exists():
            Path(self.checkpoint_file).unlink()
            print("進度記錄已清除。")

    def _worker(self, plates_chunk: list, records: list, output_cols: list,
                plate_to_record_indexes: dict, written_indexes: set,
                cache: dict, lock: threading.Lock, write_lock: threading.Lock,
                counter: list, total_unique: int, stop_event: threading.Event):
        """每個 thread 獨立啟動自己的瀏覽器，處理分配到的車牌清單"""
        stealth = Stealth()
        with sync_playwright() as p:
            browser = p.chromium.launch(
                headless=True,
                args=["--disable-blink-features=AutomationControlled"]
            )
            context = browser.new_context(
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/124.0.0.0 Safari/537.36"
                ),
                viewport={"width": 1280, "height": 800},
                locale="en-IN",
            )
            page = context.new_page()
            stealth.apply_stealth_sync(page)

            consecutive_fail = 0
            for plate in plates_chunk:
                if stop_event.is_set():
                    break
                try:
                    model, result = self._query_plate(page, plate, stop_event)
                except LoginRequiredError:
                    # 不寫入結果、不存 checkpoint，讓這筆之後重跑時會再查一次
                    self.login_required.set()
                    stop_event.set()
                    break
                consecutive_fail = consecutive_fail + 1 if result == "查詢失敗" else 0
                # 先在鎖內更新共享狀態，再複製快照供 checkpoint 寫入
                with lock:
                    cache[plate] = (model, result)
                    counter[0] += 1
                    flag = "✅" if result == "是" else ""
                    print(f"[{counter[0]:3}/{total_unique}] {plate:<18} | {model:<35} | {result} {flag}")
                    self._append_log(plate, model, result)

                    rows_to_write = []
                    for idx in plate_to_record_indexes.get(plate, []):
                        if idx in written_indexes:
                            continue
                        record = records[idx]
                        rows_to_write.append({**record, "vehicle_model": model, "is_target": result})
                        written_indexes.add(idx)

                    checkpoint_snapshot = dict(cache)

                if rows_to_write:
                    with write_lock:
                        self._append_rows(rows_to_write, output_cols)

                try:
                    self._save_checkpoint(checkpoint_snapshot)
                except Exception as e:
                    # checkpoint 失敗不應中斷查詢；下次成功時仍會覆蓋成最新進度
                    print(f"⚠️ checkpoint 寫入失敗：{str(e)[:80]}")

                if consecutive_fail >= self.backoff_threshold:
                    print(f"⚠️ 連續 {consecutive_fail} 筆查詢失敗，疑似被限流，暫停 {self.backoff_cooldown_sec:.0f} 秒降溫...")
                    stop_event.wait(self.backoff_cooldown_sec)  # 用 Event.wait 取代 sleep，中斷訊號可立即打斷等待
                    consecutive_fail = 0
                else:
                    stop_event.wait(self._jittered_delay())

            browser.close()

    def _jittered_delay(self) -> float:
        """在設定的 delay_sec 上下 ±30% 隨機抖動，避免固定節奏被判定為機器流量。"""
        return random.uniform(self.delay_sec * 0.7, self.delay_sec * 1.3)

    def _append_log(self, plate: str, model: str, result: str):
        """將每筆查詢結果即時 append 到獨立 log 檔，即使 output/checkpoint 又出意外也能從這裡救回資料。"""
        line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} | {plate} | {model} | {result}\n"
        with open(self.log_file, "a", encoding="utf-8") as f:
            f.write(line)

    def _save_checkpoint(self, cache_snapshot: dict):
        """將目前 cache 寫入進度記錄檔（每筆查詢後呼叫）"""
        import threading as _threading
        tmp_file = self.checkpoint_file + f".{_threading.get_ident()}.tmp"
        with open(tmp_file, "w", encoding="utf-8") as f:
            json.dump(cache_snapshot, f, ensure_ascii=False)
        Path(tmp_file).replace(self.checkpoint_file)

    def _init_output_file(self, fieldnames: list):
        """初始化結果檔並寫入表頭。"""
        with open(self.output_file, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=fieldnames, quoting=csv.QUOTE_ALL)
            w.writeheader()

    def _append_rows(self, rows: list, fieldnames: list):
        """將多筆結果追加到結果檔。"""
        with open(self.output_file, "a", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=fieldnames, quoting=csv.QUOTE_ALL)
            w.writerows(rows)

    def _query_plate(self, page, plate: str, stop_event: threading.Event = None) -> tuple:
        """查詢單一車牌，回傳 (vehicle_model, is_target)；失敗時依 retry_count 自動重試。

        若 stop_event 已被設定（使用者按了 Ctrl+C），不會再進行下一次重試，直接回傳，
        避免中斷後還要傻等最多 3 次 x 25 秒的重試才停下來。當下正在進行中的那一次
        page.goto() 仍無法從外部中途打斷（Playwright 的限制），最壞情況只會卡在
        「目前這一次」的 timeout（最多 25 秒），不會再疊加後面的重試時間。
        """
        last_err = ""
        for attempt in range(self.retry_count + 1):
            if stop_event is not None and stop_event.is_set():
                break
            try:
                page.goto(
                    f"https://vehicleinfo.app/rc-details/{plate}?rc_no={plate}",
                    wait_until="networkidle", timeout=25000
                )
                if "/garage/" in page.url:
                    raise LoginRequiredError(page.url)
                page.wait_for_timeout(2000)
                content = page.inner_text("body")
                model = self.parser.extract_model(content, plate)
                return model, self.classifier.classify(model)
            except LoginRequiredError:
                raise  # 被導向登入頁時重試也沒用，直接往上拋讓整批停止
            except Exception as e:
                last_err = str(e)[:50]
                if attempt < self.retry_count and not (stop_event is not None and stop_event.is_set()):
                    time.sleep(2 + attempt)  # 重試前短暫等待，逐次拉長
        return last_err, "查詢失敗"

    def _print_summary(self, start_time: float):
        elapsed = int(time.time() - start_time)
        h, rem  = divmod(elapsed, 3600)
        m, s    = divmod(rem, 60)
        with open(self.output_file, encoding="utf-8-sig") as f:
            rows = list(csv.DictReader(f))
        print(f"\n{'='*50}")
        print(f"✅ Tutu車：          {sum(1 for r in rows if r['is_target']=='是')} 筆")
        print(f"❌ 其他車種：        {sum(1 for r in rows if r['is_target']=='否')} 筆")
        print(f"❌ 車牌無效：        {sum(1 for r in rows if r['is_target']=='車牌無效')} 筆")
        print(f"❌ 無資料：          {sum(1 for r in rows if r['is_target']=='無資料')} 筆")
        print(f"⚠️  查詢失敗：        {sum(1 for r in rows if r['is_target']=='查詢失敗')} 筆 (需再次複查)")
        print(f"\n執行設定：Threads={self.threads}, Delay_Sec={self.delay_sec}")
        print(f"總耗時：{h:02d} 時 {m:02d} 分 {s:02d} 秒")
        print(f"結果存至：{self.output_file}")


# ---------------------------------------------------------------------------
# 5. 入口
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    runner = VehicleQueryRunner(
        input_file           = INPUT_FILE,
        plate_col            = PLATE_COL,
        delay_sec            = DELAY_SEC,
        threads              = THREADS,
        retry_count          = RETRY_COUNT,
        backoff_threshold    = BACKOFF_THRESHOLD,
        backoff_cooldown_sec = BACKOFF_COOLDOWN_SEC,
    )
    runner.run()
