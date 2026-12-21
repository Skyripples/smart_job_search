# Smart Job Search V1.1.0

Smart Job Search 提供臺中市 29 區的台灣就業通職缺搜尋，以及中科臺中園區和南屯精密機械科技創新園區的公司名錄。園區職缺依明載的工作地點比對名冊廠址。

## 目前功能

- 從中科官方開放資料下載公司名單，驗證欄位並產生 CSV、JSON 和資料摘要。
- 在命令列用關鍵字、園區、產業及地址交叉篩選公司。
- 公司名錄首頁提供關鍵字與園區篩選、公司廠址及資本額明細，以及右上角的深色模式開關。
- 職缺搜尋支援園區、行政區、薪資、工作性質、學經歷、班別和排除條件，也能只顯示已確認園區廠址的職缺。按下「搜尋」後才顯示結果，按「清除」會收起結果。
- 職缺搜尋預設範圍為全臺中市，依實際工作地點分類，每頁可顯示 20、50 或 100 筆。
- 以臺中稅籍、全國名稱及公開統一編號三階段匹配公司，可展開查看已取得的資本額、統一編號、組織別及營業登記地址。
- 收藏與職缺篩選條件儲存在瀏覽器，重新整理後可繼續使用。
- Python 更新指令保留職缺異動歷史，GitHub Actions 可每日更新資料並部署 Pages。

## 預覽介面

根目錄的 [index.html](index.html) 透過 HTTP 讀取 [兩園區名冊 CSV](data/processed/taichung_park_rosters_2026-12-11.csv)，涵蓋中科臺中園區及南屯精密機械科技創新園區，共 319 筆。名冊未提供產業欄位，因此頁面上的產業篩選目前停用。

選好園區或輸入關鍵字後，按「搜尋」才會更新結果。「清除」會重設篩選條件並清空結果。

在 `smart_job_search` 的上一層目錄執行 `python -m http.server 8000 --bind 127.0.0.1`，再開啟 [http://127.0.0.1:8000/smart_job_search/](http://127.0.0.1:8000/smart_job_search/)。

## 資料來源與範圍

- 主來源：[政府資料開放平臺－中部科學園區管理局核准入區廠商一覽](https://data.gov.tw/dataset/41197)
- 提供機關：國家科學及技術委員會中部科學園區管理局
- 官方欄位：統計年月、廠商代碼、中英文名稱、基地別、主產業、地址、電話、產品描述
- 官方資料更新頻率標示為「不定期」，程式會分別保存資料期別與實際擷取時間。

官方開放資料採用「核准入區廠商」口徑。[中科官網的廠商查詢](https://www.ctsp.gov.tw/chinese/03-Intro/05-search.aspx?fr=1028&no=1033&v=1)則以已辦公司登記的廠商為範圍。

## 每日職缺更新與發布

[每日更新工作流程](.github/workflows/update-jobs.yml) 在臺灣時間每天 08:15 執行 `python -X utf8 -m smart_job_search.taiwanjobs_daily`，也可從 Actions 手動執行。流程共用 29 區的職缺資料，重用雇主統編快取，並按臺灣曆月快取全國稅籍。蒐集與比對成功後，才提交全市與兩園區的三份職缺 JSON、SQLite 歷史資料庫，並部署 GitHub Pages。

首次啟用時：

1. 確認預設分支已包含工作流程、首頁、Python 模組與 `data/processed/` 下的全市職缺 JSON、兩份園區職缺 JSON 及 `taiwanjobs_history.sqlite3`，供首次執行建立比對基準。
2. 在 GitHub 儲存庫的 **Settings → Actions → General** 確認允許此流程使用 GitHub 官方 Actions，並確認分支規則允許流程透過 `GITHUB_TOKEN` 提交資料。工作流程已為更新工作指定 `contents: write`。
3. 在 **Settings → Pages → Build and deployment → Source** 選擇 **GitHub Actions**。若 `github-pages` 環境有部署限制，請允許預設分支部署，並依每日自動執行需求設定審核規則。
4. 開啟 **Actions → Update TaiwanJobs and publish Pages → Run workflow**，選擇預設分支。確認 Summary 的全市職缺數、公司匹配率、園區職缺數及異動統計，並檢查資料提交與 Pages 部署結果。

職缺來源為[台灣就業通職缺清單](https://data.gov.tw/dataset/44062)，公司資料來自[財政部全國營業稅籍登記資料集](https://data.gov.tw/dataset/9400)。全國稅籍原始檔及雇主查詢快取透過 Actions 快取保存。

## 安裝

需要 Python 3.10 以上。專案本身沒有第三方套件依賴。

```powershell
git clone https://github.com/Skyripples/smart_job_search.git
cd smart_job_search
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
.\.venv\Scripts\Activate.ps1
```

## 使用

下載官方 CSV、驗證欄位並產生標準化的 CSV/JSON：

```powershell
smart-job-search collect
```

資料會寫入下列本機路徑。蒐集產物由程式產生並保留在本機。

- `data/raw/`：每次擷取的原始官方 CSV（不納入 Git）
- `data/processed/ctsp_companies.csv`：供查詢的標準化資料
- `data/processed/ctsp_companies.json`：相同資料的 JSON 版本
- `data/processed/metadata.json`：來源、擷取時間、資料期別與筆數

查看摘要：

```powershell
smart-job-search summary
```

篩選公司：

```powershell
# 台中園區的精密機械公司
smart-job-search search --park 台中 --industry 精密機械

# 地址在臺中，且名稱/產業/產品描述等欄位含「半導體」
smart-job-search search --city 臺中 --keyword 半導體

# 多個同類條件採 OR；不同類條件採 AND
smart-job-search search --park 后里 --park 二林 --industry 積體電路

# 輸出 JSON 或 CSV；-1 表示不限制筆數
smart-job-search search --keyword 晶圓 --format json --limit -1
```

`--keyword` 可重複使用，多個關鍵字必須全部命中；搜尋範圍含中英文公司名、園區、產業、地址與產品描述。

## 測試

```powershell
python -m unittest discover -s tests -v
```


