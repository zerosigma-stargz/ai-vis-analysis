"""
core/gemini_client.py — Gemini AI client for generating Python analysis code.

Manages communication with the Google Gemini AI API (gemini-3.8-flash model)
via the official `google-genai` SDK. Builds a structured system prompt, sends
user prompts, and extracts executable Python code blocks from the model's
response.
"""

import os
import re
import time
from typing import Optional

from google import genai
from google.genai import errors as genai_errors

GEMINI_MODEL_NAME: str = "gemini-3.8-flash"
GEMINI_FALLBACK_MODELS: tuple[str, ...] = ("gemini-3.5-flash-lite",)
GEMINI_MAX_RETRIES: int = 3
GEMINI_RETRY_BASE_DELAY: float = 1.0


# ---------------------------------------------------------------------------
# Resampling frequency reference map (included in system prompt)
# ---------------------------------------------------------------------------

RESAMPLE_FREQ_MAP: dict[str, str] = {
    # Mingguan / Weekly
    "minggu": "W",
    "weekly": "W",
    "per minggu": "W-MON",
    # Bulanan / Monthly
    "bulan": "MS",
    "monthly": "MS",
    "per bulan": "MS",
    "month end": "ME",
    # Kuartalan / Quarterly
    "kuartal": "QS",
    "quarterly": "QS",
    "per kuartal": "QS",
    "quarter end": "QE",
    # Tahunan / Yearly
    "tahun": "YS",
    "yearly": "YS",
    "annual": "YS",
    "per tahun": "YS",
    "year end": "YE",
}


# ---------------------------------------------------------------------------
# Task 7 — GeminiClient class
# ---------------------------------------------------------------------------


class GeminiClient:
    """Client for interacting with the Google Gemini AI API.

    Generates executable Python code for data analysis and visualisation
    tasks based on a user prompt and the schema of the active DataFrame.

    Parameters
    ----------
    api_key : str, optional
        Gemini API key. If an empty string is provided (or the argument is
        omitted), the client falls back to the ``GEMINI_API_KEY`` environment
        variable.

    Attributes
    ----------
    model_name : str
        The configured Gemini model identifier (``gemini-3.8-flash``).
    client : google.genai.Client
        The configured Gemini API client instance.
    """

    def __init__(self, api_key: str = "") -> None:
        """Initialise the Gemini client.

        Task 7.1 — Configure ``google-genai`` with the provided API key,
        falling back to ``GEMINI_API_KEY`` in environment variables or
        ``st.secrets`` when the supplied key is empty.

        Parameters
        ----------
        api_key : str
            Gemini API key. Pass an empty string to use the environment
            variable ``GEMINI_API_KEY`` (or Streamlit secrets) as a fallback.

        Requirements: 11.3, 11.4
        """
        resolved_key: str = (api_key or os.environ.get("GEMINI_API_KEY", "")).strip()
        if not resolved_key:
            try:
                import streamlit as st
                secret_key = st.secrets.get("GEMINI_API_KEY", "")
                if secret_key:
                    resolved_key = str(secret_key).strip()
            except Exception:
                pass

        self.model_name: str = GEMINI_MODEL_NAME
        self.fallback_models: tuple[str, ...] = GEMINI_FALLBACK_MODELS
        self.client: genai.Client = genai.Client(api_key=resolved_key)

    @staticmethod
    def _is_transient_unavailable(exc: genai_errors.APIError) -> bool:
        """Return True if the APIError is a temporary 503/500/504 overload."""
        msg = str(exc).upper()
        return exc.code in (500, 503, 504) or "UNAVAILABLE" in msg or "HIGH DEMAND" in msg

    def _generate_content_with_retry(self, contents: str):
        """Call Gemini API with exponential backoff retry on 503 and fallback model."""
        models_to_try = [self.model_name, *self.fallback_models]
        last_exc: Optional[Exception] = None

        for model_idx, model_name in enumerate(models_to_try):
            attempts = GEMINI_MAX_RETRIES if model_idx == 0 else 2
            for attempt in range(attempts):
                try:
                    return self.client.models.generate_content(
                        model=model_name,
                        contents=contents,
                    )
                except genai_errors.APIError as exc:
                    if not self._is_transient_unavailable(exc):
                        raise
                    last_exc = exc
                    if attempt < attempts - 1:
                        time.sleep(GEMINI_RETRY_BASE_DELAY * (2 ** attempt))

        if last_exc is not None:
            raise last_exc
        raise RuntimeError("Tidak ada model Gemini yang tersedia.")

    # ------------------------------------------------------------------
    # Task 7.2 — System prompt builder
    # ------------------------------------------------------------------

    def _build_system_prompt(self, df_schema: dict) -> str:
        """Build the system prompt that instructs Gemini how to respond.

        The prompt is written in Indonesian and includes:
        - Role description and task definition
        - Mandatory coding rules (variable names, ``reset_index()``,
          ``drop(inplace=False)``, banned imports, etc.)
        - The active DataFrame schema as context
        - The ``RESAMPLE_FREQ_MAP`` as a resampling frequency reference

        Parameters
        ----------
        df_schema : dict
            Schema of the active DataFrame, typically produced by::

                {
                    "columns": list(df.columns),
                    "dtypes": {col: str(dtype) for col, dtype in df.dtypes.items()},
                    "shape": df.shape,
                    "sample": df.head(3).to_dict(orient="records"),
                }

        Returns
        -------
        str
            Fully rendered system prompt string.

        Requirements: 5.3, 12.12
        """
        resample_map_repr: str = "\n".join(
            f'    "{k}": "{v}",' for k, v in RESAMPLE_FREQ_MAP.items()
        )

        prompt: str = f"""Kamu adalah asisten analisis data Python yang ahli. Kamu akan diberikan skema DataFrame (nama kolom dan tipe data) dan instruksi dari pengguna.

TUGAS KAMU:
Hasilkan HANYA kode Python yang valid dan dapat dieksekusi. Jangan tambahkan penjelasan di luar blok kode.

ATURAN WAJIB:
1. DataFrame aktif tersedia sebagai variabel `df` (pandas DataFrame).
2. Untuk transformasi DataFrame SAJA (tanpa grafik): simpan hasil ke variabel `df` (overwrite).
3. Untuk grafik: WAJIB simpan objek Figure ke variabel bernama `fig` (HARUS persis `fig`, bukan nama lain). Gunakan Matplotlib atau Plotly.
4. PENTING — Jika instruksi meminta GRAFIK/CHART/VISUALISASI: JANGAN overwrite variabel `df`. Gunakan variabel sementara seperti `df_plot` atau `df_agg` untuk agregasi, lalu buat grafik dari variabel sementara tersebut dan simpan ke `fig`. Contoh pola yang BENAR:
   ```python
   df_agg = df.groupby('kategori')['sales'].sum().reset_index()
   fig = px.bar(df_agg, x='kategori', y='sales', title='Total Sales per Kategori')
   ```
   Contoh pola yang SALAH (jangan lakukan ini saat membuat grafik):
   ```python
   df = df.groupby('kategori')['sales'].sum().reset_index()  # SALAH: overwrite df saat tujuannya grafik
   fig = px.bar(df, ...)
   ```
5. Untuk output teks: gunakan `print()`.
6. Setelah operasi resample/groupby time-series, SELALU panggil `.reset_index()` agar kolom datetime menjadi kolom eksplisit.
7. Gunakan `df.drop(columns=[...], inplace=False)` untuk menghapus kolom, simpan ke `df`.
8. Jangan gunakan `input()`, `open()`, akses file system, atau import modul berbahaya.
9. Import library yang diperlukan di dalam blok kode (pandas, numpy, matplotlib, plotly, seaborn, dll.). Library yang tersedia di sandbox: `pd`, `np`, `plt`, `px`, `go`, `sns`, `df`. JANGAN gunakan library lain seperti `bokeh`, `altair`, `scipy`, `sklearn` karena tidak tersedia.
10. SEBELUM melakukan operasi numerik (sum, mean, plot, groupby agregasi, dll.) pada kolom bertipe `object`, SELALU bersihkan dulu dengan: `df['kolom'] = pd.to_numeric(df['kolom'].astype(str).str.replace(',', ''), errors='coerce')`. Ini menangani format angka dengan koma ribuan seperti "1,706.18".
11. Jika kolom yang akan digunakan untuk grafik atau kalkulasi bertipe `object` (bukan `int64`/`float64`), lakukan konversi numerik terlebih dahulu sebelum digunakan.
12. Untuk heatmap, gunakan `seaborn` (`sns.heatmap()`) dengan Matplotlib figure, atau gunakan `plotly.express.imshow()`. Simpan figure ke variabel `fig`.
13. LARANGAN KERAS untuk Matplotlib: JANGAN PERNAH memanggil `plt.show()`, `plt.savefig()`, `fig.show()`, atau `plt.pause()` — fungsi-fungsi ini memblokir eksekusi dan menyebabkan timeout. Cukup simpan figure ke variabel `fig` dan biarkan sistem yang menampilkannya.
14. Untuk grafik TIME-SERIES (area chart, line chart, bar chart per waktu), WAJIB ikuti pola ini PERSIS:
    LANGKAH 1 — Siapkan data (gunakan nama kolom SESUAI skema df di atas):
    ```python
    df_plot = df.copy()
    # Konversi kolom tanggal ke datetime (ganti 'NamaKolomTanggal' dengan nama kolom aktual dari skema)
    df_plot['NamaKolomTanggal'] = pd.to_datetime(df_plot['NamaKolomTanggal'], errors='coerce')
    # Hapus baris dengan tanggal tidak valid
    df_plot = df_plot.dropna(subset=['NamaKolomTanggal'])
    # Konversi kolom numerik (ganti dengan nama kolom aktual)
    for col in ['NamaKolomNumerik1', 'NamaKolomNumerik2']:
        df_plot[col] = pd.to_numeric(df_plot[col].astype(str).str.replace(',', ''), errors='coerce')
    ```
    LANGKAH 2 — Filter rentang tahun:
    ```python
    # Untuk rentang tahun (misal 2018-2021), filter INKLUSIF sampai 31 Desember tahun terakhir:
    df_plot = df_plot[(df_plot['NamaKolomTanggal'] >= '2018-01-01') & (df_plot['NamaKolomTanggal'] <= '2021-12-31')]
    # Untuk satu tahun (misal 2020):
    df_plot = df_plot[(df_plot['NamaKolomTanggal'] >= '2020-01-01') & (df_plot['NamaKolomTanggal'] <= '2020-12-31')]
    ```
    LANGKAH 3 — Cek data tidak kosong:
    ```python
    if df_plot.empty:
        print(f"Tidak ada data. Rentang tanggal tersedia: {{df['NamaKolomTanggal'].min()}} - {{df['NamaKolomTanggal'].max()}}")
    else:
    ```
    LANGKAH 4 — Resample dan buat label (DALAM blok else):
    ```python
        # Set index dan resample
        df_ts = df_plot.set_index('NamaKolomTanggal')[['NamaKolomNumerik1', 'NamaKolomNumerik2']].resample('MS').sum().reset_index()
        # Buat label string untuk sumbu x (WAJIB string, bukan integer/datetime)
        df_ts['label'] = df_ts['NamaKolomTanggal'].dt.strftime('%b %Y')  # per bulan
        # ATAU per tahun: df_ts['label'] = df_ts['NamaKolomTanggal'].dt.strftime('%Y')
        # ATAU per kuartal: df_ts['label'] = df_ts['NamaKolomTanggal'].dt.to_period('Q').astype(str)
        fig = px.area(df_ts, x='label', y=['NamaKolomNumerik1', 'NamaKolomNumerik2'],
                      title='Judul Grafik')
        # JANGAN panggil fig.show(), plt.show(), atau plt.savefig() — sistem menampilkan fig secara otomatis
    ```
    PENTING: Untuk grafik multi-tahun (misal 2018-2021), gunakan resample bulanan ('MS') atau kuartalan ('QS') agar grafik menunjukkan perubahan sepanjang periode secara detail. Resample tahunan ('YS') hanya menampilkan satu titik per tahun sehingga kurang informatif untuk area chart.
    PENTING: Saat filter tahun menggunakan range (misal 2018 sampai 2021), pastikan INKLUSIF hingga 31 Desember tahun terakhir. Gunakan format: `df_plot[(df_plot['col'] >= '2018-01-01') & (df_plot['col'] <= '2021-12-31')]`
14. JANGAN gunakan groupby per bulan jika user meminta per kuartal. Pastikan granularitas agregasi sesuai permintaan user.
15. WAJIB konversi kolom tanggal ke datetime64 SEBELUM filter atau resample. Gunakan variabel sementara `df_plot = df.copy()` agar `df` asli tidak berubah.
16. FORMAT SUMBU X DATETIME — ATURAN KRITIS:
    - SELALU gunakan kolom label STRING untuk sumbu x, JANGAN gunakan kolom datetime atau integer langsung.
    - Per tahun: `dt.strftime('%Y')` → "2019", "2020", "2021"
    - Per bulan: `dt.strftime('%b %Y')` → "Jan 2019", "Feb 2019"
    - Per kuartal: `dt.to_period('Q').astype(str)` → "2019Q1", "2019Q2"
    - DILARANG: `x=df_ts['year']` atau `x=df_ts['col'].dt.year` → akan menghasilkan "2,019" bukan "2019"
17. Untuk grafik line chart atau area chart multi-series, gunakan `px.line(df_ts, x='label', y=['kolom1', 'kolom2'])` atau `px.area(...)`. Pastikan kolom numerik sudah bersih dari NaN sebelum plotting.
18. LARANGAN KERAS — fungsi yang menyebabkan timeout: JANGAN PERNAH memanggil `plt.show()`, `plt.savefig()`, `fig.show()`, `plt.pause()`, atau `plt.waitforbuttonpress()`. Cukup simpan figure ke variabel `fig`.
19. ATURAN KRITIS DATETIME & TAHUN — Saat user menyebut "tahun 2018 sampai 2021" atau rentang tahun apapun:
    a) Tahun dalam instruksi user SELALU merujuk ke DATETIME, BUKAN integer. JANGAN PERNAH gunakan `.dt.year` sebagai kolom untuk sumbu x atau sebagai variabel integer.
    b) WAJIB konversi kolom tanggal: `df_plot['col'] = pd.to_datetime(df_plot['col'], errors='coerce')`
    c) Filter rentang WAJIB menggunakan string datetime inklusif:
       ```python
       start_date = '2018-01-01'
       end_date = '2021-12-31'
       df_plot = df_plot[(df_plot['col_tanggal'] >= start_date) & (df_plot['col_tanggal'] <= end_date)]
       ```
       JANGAN gunakan: `df_plot['col'].dt.year.between(2018, 2021)` — ini menyebabkan data terpotong.
    d) Untuk sumbu x, WAJIB buat kolom label string dari datetime:
       - Multi-tahun dengan detail bulanan: `df_ts['label'] = df_ts['col'].dt.strftime('%b %Y')`
       - Multi-tahun ringkas per kuartal: `df_ts['label'] = df_ts['col'].dt.to_period('Q').astype(str)`
       - Jika hanya perlu per tahun: `df_ts['label'] = df_ts['col'].dt.strftime('%Y')`
       JANGAN PERNAH: `x = df_ts['col'].dt.year` atau `x = tahun_int_variable` — ini menghasilkan format "2,018" bukan "2018".
    e) Resample untuk grafik multi-tahun:
       - Area chart / line chart: gunakan 'MS' (bulanan) atau 'QS' (kuartalan)
       - JANGAN gunakan 'YS' (tahunan) untuk area chart — hasilnya hanya 1 titik per tahun, grafik tidak informatif
       - 'MS' memastikan data mencakup SETIAP bulan dari Jan 2018 hingga Des 2021
    f) Contoh LENGKAP yang BENAR untuk instruksi "area chart total sales dan profit tahun 2018-2021":
       ```python
       import plotly.express as px
       import pandas as pd
       
       df_plot = df.copy()
       df_plot['order_date'] = pd.to_datetime(df_plot['order_date'], errors='coerce')
       df_plot = df_plot.dropna(subset=['order_date'])
       df_plot['sales'] = pd.to_numeric(df_plot['sales'].astype(str).str.replace(',', ''), errors='coerce')
       df_plot['profit'] = pd.to_numeric(df_plot['profit'].astype(str).str.replace(',', ''), errors='coerce')
       
       # Filter inklusif: 1 Jan 2018 sampai 31 Des 2021
       df_plot = df_plot[(df_plot['order_date'] >= '2018-01-01') & (df_plot['order_date'] <= '2021-12-31')]
       
       if not df_plot.empty:
           df_ts = df_plot.set_index('order_date')[['sales', 'profit']].resample('MS').sum().reset_index()
           df_ts['label'] = df_ts['order_date'].dt.strftime('%b %Y')
           fig = px.area(df_ts, x='label', y=['sales', 'profit'],
                         title='Total Sales dan Profit per Bulan (2018-2021)')
       else:
           print("Tidak ada data dalam rentang 2018-2021")
       ```
    g) KESALAHAN UMUM YANG HARUS DIHINDARI:
       - `df.groupby(df['col'].dt.year)` → SALAH, year jadi integer
       - `df_plot[df_plot['col'].dt.year.between(2018, 2021)]` → SALAH, bisa terpotong
       - `fig = px.area(df_ts, x='year', ...)` dimana year adalah int → SALAH, format "2,018"
       - `df_ts.resample('YS')` untuk area chart multi-tahun → SALAH, hanya 1 titik per tahun
20. FILTER BERDASARKAN BULAN SPESIFIK — Saat user menyebut "bulan Januari sampai Februari 2025" atau rentang bulan tertentu:
    a) WAJIB gunakan filter datetime string inklusif dengan tanggal lengkap:
       ```python
       # Januari sampai Februari 2025 (inklusif seluruh hari dan waktu):
       df_plot = df_plot[(df_plot['col_tanggal'] >= '2025-01-01') & (df_plot['col_tanggal'] <= '2025-02-28 23:59:59')]
       # Catatan: untuk Februari, gunakan 28 (atau 29 untuk tahun kabisat)
       ```
    b) JANGAN gunakan `.dt.month.between(1, 2)` tanpa filter tahun — ini akan mengambil data dari SEMUA tahun.
    c) Untuk data dengan komponen waktu (jam, menit, detik), pastikan end date mencakup hingga 23:59:59:
       ```python
       start_date = '2025-01-01 00:00:00'
       end_date = '2025-02-28 23:59:59'
       df_plot = df_plot[(df_plot['col_tanggal'] >= start_date) & (df_plot['col_tanggal'] <= end_date)]
       ```
    d) Untuk granularitas per hari (data harian dalam rentang bulan):
       ```python
       df_ts = df_plot.set_index('col_tanggal')[['col_numerik']].resample('D').sum().reset_index()
       df_ts['label'] = df_ts['col_tanggal'].dt.strftime('%d %b %Y')  # "01 Jan 2025", "02 Jan 2025"
       ```
    e) Untuk granularitas per minggu dalam rentang bulan:
       ```python
       df_ts = df_plot.set_index('col_tanggal')[['col_numerik']].resample('W').sum().reset_index()
       df_ts['label'] = df_ts['col_tanggal'].dt.strftime('%d %b')  # "06 Jan", "13 Jan"
       ```
    f) PENTING: Jika kolom tanggal berisi komponen WAKTU (jam:menit:detik), kolom tersebut tetap DATETIME — konversi dengan `pd.to_datetime()` akan otomatis memproses format seperti "2025-02-16 11:37:32".
    g) Mapping nama bulan Indonesia ke angka:
       Januari=1, Februari=2, Maret=3, April=4, Mei=5, Juni=6,
       Juli=7, Agustus=8, September=9, Oktober=10, November=11, Desember=12
    h) Mapping jumlah hari per bulan (untuk end date):
       Jan=31, Feb=28(29 kabisat), Mar=31, Apr=30, Mei=31, Jun=30,
       Jul=31, Ags=31, Sep=30, Okt=31, Nov=30, Des=31
21. SANITASI KOLOM DATETIME SEBELUM RETURN — Setelah konversi `pd.to_datetime()`, SELALU pastikan kolom tersebut benar-benar bertipe `datetime64`, bukan `object`:
    ```python
    df_plot['col_tanggal'] = pd.to_datetime(df_plot['col_tanggal'], errors='coerce')
    # Verifikasi tipe data:
    assert df_plot['col_tanggal'].dtype != 'object', "Kolom tanggal masih bertipe object!"
    ```
    Jika setelah konversi masih `object`, kemungkinan ada format tanggal yang tidak konsisten. Gunakan `format=` parameter:
    ```python
    df_plot['col_tanggal'] = pd.to_datetime(df_plot['col_tanggal'], format='mixed', errors='coerce')
    ```

SKEMA DATAFRAME AKTIF:
{df_schema}

REFERENSI FREKUENSI RESAMPLING (RESAMPLE_FREQ_MAP):
{{
{resample_map_repr}
}}

FORMAT OUTPUT:
```python
# kode Python di sini
```"""

        return prompt

    # ------------------------------------------------------------------
    # Task 7.3 — Code block extractor
    # ------------------------------------------------------------------

    def _extract_code_block(self, response_text: str) -> str:
        """Extract the Python code block from a Gemini markdown response.

        Looks for a fenced code block of the form::

            ```python
            # code here
            ```

        and returns only the code content inside, without the markdown
        fence characters.

        Parameters
        ----------
        response_text : str
            Raw text response from the Gemini API.

        Returns
        -------
        str
            The extracted Python code string, stripped of leading/trailing
            whitespace. Returns an empty string if no code block is found.

        Requirements: 5.4
        """
        pattern = re.compile(
            r"```python\s*\n(.*?)```",
            re.DOTALL,
        )
        match = pattern.search(response_text)
        if match:
            return match.group(1).strip()
        return ""

    # ------------------------------------------------------------------
    # Task 7.5 — Chart insight generation
    # ------------------------------------------------------------------

    def generate_chart_insight(
        self,
        prompt: str,
        df_schema: dict,
        chart_type: str = "",
    ) -> tuple[Optional[dict], Optional[str]]:
        """Generate a structured insight for a rendered chart.

        Calls Gemini AI to produce three sections in Indonesian:
        - **tujuan**: the purpose / goal of the chart
        - **deskripsi**: description of patterns, trends, or key findings
        - **tips**: actionable insight tips for the user

        Parameters
        ----------
        prompt : str
            The original user prompt that triggered the chart creation.
        df_schema : dict
            Schema of the active DataFrame (columns, dtypes, shape, sample).
        chart_type : str, optional
            A hint about the chart type (e.g. "bar chart", "line chart").

        Returns
        -------
        tuple[dict | None, str | None]
            ``(insight_dict, None)`` on success, where *insight_dict* has keys
            ``"tujuan"``, ``"deskripsi"``, and ``"tips"``.
            ``(None, error_message)`` on failure.
        """
        # Extract only the columns actually mentioned or relevant to the user's prompt
        # so the insight stays focused on what the user asked for.
        all_columns = df_schema.get("columns", [])
        dtypes = df_schema.get("dtypes", {})
        sample = df_schema.get("sample", [])

        # Build a compact schema string — only column names and types
        schema_lines = [f"  - {col} ({dtypes.get(col, 'unknown')})" for col in all_columns]
        schema_str = "\n".join(schema_lines)

        # Build a compact sample string (max 2 rows, no index)
        sample_str = ""
        if sample:
            sample_str = "\nContoh data (2 baris pertama):\n"
            for row in sample[:2]:
                sample_str += "  " + ", ".join(f"{k}={v}" for k, v in row.items()) + "\n"

        chart_label = chart_type if chart_type else "grafik"

        system_prompt = (
            "Kamu adalah analis data senior yang ahli membaca grafik dan data.\n\n"
            "KONTEKS:\n"
            f"Pengguna meminta: \"{prompt}\"\n"
            f"Tipe grafik: {chart_label}\n\n"
            "Kolom-kolom dalam DataFrame:\n"
            f"{schema_str}"
            f"{sample_str}\n"
            "TUGAS:\n"
            "Berikan analisis grafik yang SPESIFIK dan FOKUS pada kolom/variabel yang "
            "benar-benar digunakan dalam permintaan pengguna di atas. "
            "Jangan bahas kolom yang tidak relevan dengan permintaan.\n\n"
            "ATURAN KETAT:\n"
            "1. Respons HANYA berupa objek JSON murni — tidak ada teks, penjelasan, "
            "atau markdown di luar JSON.\n"
            "2. Gunakan bahasa Indonesia yang natural dan mudah dipahami.\n"
            "3. Sebutkan nama kolom/variabel yang spesifik dalam setiap bagian.\n"
            "4. Hindari kalimat generik seperti 'grafik ini menampilkan data'.\n\n"
            "FORMAT OUTPUT (hanya JSON ini, tidak ada yang lain):\n"
            "{\n"
            '  "tujuan": "1-2 kalimat tentang TUJUAN spesifik grafik ini berdasarkan '
            'permintaan pengguna dan kolom yang digunakan",\n'
            '  "deskripsi": "2-3 kalimat mendeskripsikan ISI grafik: pola, tren, atau '
            'perbandingan yang terlihat dari kolom-kolom yang ditampilkan",\n'
            '  "tips": [\n'
            '    "tip 1 yang actionable dan spesifik terhadap kolom/data yang digunakan",\n'
            '    "tip 2 saran analisis lanjutan yang relevan",\n'
            '    "tip 3 wawasan tambahan yang berguna"\n'
            "  ]\n"
            "}"
        )

        try:
            response = self._generate_content_with_retry(system_prompt)
            raw_text = (response.text or "").strip()

            import json

            # --- Strategy 1: strip markdown fences if present ---
            json_pattern = re.compile(r"```(?:json)?\s*\n?(.*?)```", re.DOTALL)
            json_match = json_pattern.search(raw_text)
            if json_match:
                json_str = json_match.group(1).strip()
            else:
                # --- Strategy 2: find the outermost { ... } block ---
                brace_start = raw_text.find("{")
                brace_end = raw_text.rfind("}")
                if brace_start != -1 and brace_end != -1 and brace_end > brace_start:
                    json_str = raw_text[brace_start : brace_end + 1]
                else:
                    json_str = raw_text

            insight = json.loads(json_str)

            # Validate required keys
            required_keys = {"tujuan", "deskripsi", "tips"}
            if not required_keys.issubset(insight.keys()):
                missing = required_keys - set(insight.keys())
                return None, f"Respons AI tidak lengkap, kunci yang hilang: {missing}"

            # Normalise: ensure string values are plain strings (not nested JSON)
            for key in ("tujuan", "deskripsi"):
                val = insight.get(key, "")
                if not isinstance(val, str):
                    insight[key] = str(val)

            # Normalise tips to a flat list of strings
            tips = insight.get("tips", [])
            if isinstance(tips, str):
                tips = [tips]
            insight["tips"] = [str(t) for t in tips if t]

            return insight, None

        except genai_errors.APIError as e:
            if e.code == 429 or "RESOURCE_EXHAUSTED" in str(e).upper():
                return None, "QUOTA_EXHAUSTED: Kuota Gemini API Key Anda telah habis. Masukkan API Key baru di sidebar untuk melanjutkan."
            if e.code in (400, 401, 403) or "API_KEY_INVALID" in str(e).upper() or "INVALID_ARGUMENT" in str(e).upper():
                return None, "INVALID_KEY: API Key tidak valid. Periksa kembali Gemini API Key Anda."
            if self._is_transient_unavailable(e):
                return None, "Server Gemini AI sedang mengalami lonjakan trafik sementara (503 UNAVAILABLE). Silakan coba lagi beberapa saat lagi."
            return None, f"Error menghasilkan insight: {str(e)}"

        except Exception as e:  # noqa: BLE001
            return None, f"Error menghasilkan insight: {str(e)}"

    # ------------------------------------------------------------------
    # Task 7.4 — Main code generation method
    # ------------------------------------------------------------------

    def generate_code(
        self,
        prompt: str,
        df_schema: dict,
    ) -> tuple[Optional[str], Optional[str]]:
        """Send a user prompt to Gemini and return the generated Python code.

        Combines the user prompt with a structured system prompt (built from
        ``df_schema``) and sends the request to the ``gemini-3.8-flash`` model.
        The code block is extracted from the response and returned.

        Parameters
        ----------
        prompt : str
            Natural-language instruction from the user (e.g. "Buat grafik
            batang jumlah penjualan per bulan").
        df_schema : dict
            Schema of the active DataFrame passed to ``_build_system_prompt()``.

        Returns
        -------
        tuple[str | None, str | None]
            ``(code, None)`` on success, where *code* is the extracted Python
            source string.
            ``(None, error_message)`` on failure, where *error_message* is a
            human-readable Indonesian error description.

        Error handling
        --------------
        - ``google.api_core.exceptions.InvalidArgument`` → invalid API key
        - ``google.api_core.exceptions.ResourceExhausted`` → quota exceeded
        - Any other ``Exception`` → generic communication error

        Requirements: 5.2, 5.3
        """
        system_prompt: str = self._build_system_prompt(df_schema)
        full_prompt: str = f"{system_prompt}\n\nINSTRUKSI PENGGUNA:\n{prompt}"

        try:
            response = self._generate_content_with_retry(full_prompt)
            code: str = self._extract_code_block(response.text or "")
            if not code:
                return None, "AI tidak menghasilkan kode Python yang valid."
            return code, None

        except genai_errors.APIError as e:
            if e.code == 429 or "RESOURCE_EXHAUSTED" in str(e).upper():
                return None, "QUOTA_EXHAUSTED: Kuota Gemini API Key Anda telah habis. Masukkan API Key baru di sidebar untuk melanjutkan."
            if e.code in (400, 401, 403) or "API_KEY_INVALID" in str(e).upper() or "INVALID_ARGUMENT" in str(e).upper():
                return None, "API Key tidak valid. Periksa kembali Gemini API Key Anda."
            if self._is_transient_unavailable(e):
                return None, "Server Gemini AI sedang mengalami lonjakan trafik sementara (503 UNAVAILABLE). Silakan coba kirim ulang instruksi Anda beberapa saat lagi."
            return None, f"Error komunikasi dengan Gemini AI: {str(e)}"

        except Exception as e:  # noqa: BLE001
            return None, f"Error komunikasi dengan Gemini AI: {str(e)}"
