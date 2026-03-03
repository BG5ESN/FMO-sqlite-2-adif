# FMO SQLite → ADIF 导出脚本

用于把 FMO 设备导出的 QSO SQLite 数据库导出为 ADIF（`.adi` 文本），方便导入常见业余电台日志软件。

## 环境要求

- Python 3（脚本仅依赖标准库：`argparse / sqlite3 / pathlib` 等）

## 准备数据库文件（.db）

1. 打开设备 Web UI 的 QSO 页面：`http://<device-ip>/qso.html`
2. 点击“备份”，下载数据库导出文件
   - 常见文件名类似：`logBook_v1.db.export.fmo.db`

> 脚本要求数据库里存在表 `qso_logs`，否则会报错。

## 用法

在仓库目录下运行：

```bash
python export_qso_adif.py --db <你的数据库文件路径>
```

查看完整帮助：

```bash
python export_qso_adif.py -h
```

### 参数说明

- `--db`（必填）：SQLite 数据库文件路径
- `--out`（可选）：输出 `.adi` 文件路径
  - 不传时：默认在数据库同目录下生成同名 `.adi`（见下方“默认输出文件名规则”）
- `--limit`（可选）：最多导出多少条 QSO（默认：`500`）
  - 仅在未指定 `--all` 时生效
  - 必须为正整数
- `--all`（可选）：导出全部记录（可能生成很大的 `.adi` 文件）
- `--adif-ver`（可选）：写入 ADIF 头字段 `ADIF_VER`（默认：`3.1.6`）
- `--program-id`（可选）：写入 ADIF 头字段 `PROGRAMID`（默认：`FMO`）
- `--program-version`（可选）：写入 ADIF 头字段 `PROGRAMVERSION`（默认：`sqlite-export`）

## 示例

### 1) 最常用：按默认规则导出（最多 500 条）

```bash
python export_qso_adif.py --db logBook_v1.db.export.fmo.db
```

### 2) 指定输出文件，并导出最近 200 条

```bash
python export_qso_adif.py --db logBook_v1.db --out mylog.adi --limit 200
```

### 3) 导出全部记录

```bash
python export_qso_adif.py --db logBook_v1.db.export.fmo.db --all
```

## 默认输出文件名规则

当不传 `--out` 时，脚本会根据数据库文件名自动推导输出路径：

- `*.db.export.fmo.db` → 替换为 `*.adi`
  - 例如：`logBook_v1.db.export.fmo.db` → `logBook_v1.adi`
- `*.db` / `*.sqlite` / `*.sqlite3` → 替换为 `*.adi`
- 其他后缀：在原文件名后追加 `.adi`

## 输出内容说明（简要）

- 输出为 UTF-8 编码的 ADIF 文本，记录以 `<EOR>` 结尾
- 主要字段包括（视数据库内容而定）：`CALL`、`STATION_CALLSIGN`、`QSO_DATE`、`TIME_ON`、`FREQ`、`BAND`、`MODE`、`GRIDSQUARE`、`MY_GRIDSQUARE`、`COMMENT`
- 会额外保留一些 FMO 项目自定义字段到 `APP_FMO_*` 中（便于回溯原始信息）

## 运行结果

脚本会在控制台打印类似信息：

- DB 路径
- OUT 输出路径
- Limit（数字或 ALL）
- 完成后显示生成文件大小
