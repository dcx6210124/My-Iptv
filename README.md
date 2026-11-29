# IPTV 直播源自动采集器

从 GitHub 上别人维护的公开直播源里自动抓取，**逐个真实拉流测速**，剔除失效、卡顿、点播、伪源，
按「央视 / 卫视 / 体育 / NBA / 电影 / 港澳台 / 日本…」自动分类，输出 `live.txt`，每天覆盖更新。

```
拉取 15 个 GitHub 源  →  解析 m3u/txt  →  清洗去重
        ↓
按分片时长测真实吞吐（不看"能不能连上"，看"会不会卡"）
        ↓
分类 + 同频道多源排序  →  live.txt / live.m3u / channels/*.txt
```

---

## 一、本地跑一次

1. 确认装了 Python 3.8+：命令行敲 `python --version` 有版本号即可。
2. 双击 `run.bat`（首次会自动装依赖）。
3. 跑完看目录里的 `live.txt`。

命令行等价于：

```bash
pip install -r requirements.txt
python collector.py
```

常用参数：

| 命令 | 作用 |
| --- | --- |
| `python collector.py` | 完整跑（约 2 分钟） |
| `python collector.py --no-probe` | 不测速，10 秒出结果，但源质量没保证 |
| `python collector.py --mode strict` | 只要名字里明确写了 1080P/4K 的 |
| `python collector.py --workers 100 --timeout 12` | 家宽大、想更准，调高并发和超时 |
| `python collector.py --push` | 跑完自动 `git commit && git push` |

---

## 二、输出的文件

| 文件 | 说明 |
| --- | --- |
| `live.txt` | **主文件（订阅地址指向它）**。默认内容为标准 M3U 播放列表，UTF-8 编码 |
| `live.m3u` | 内容与 `live.txt` 相同，给按扩展名判断的播放器用 |
| `channels/*.txt` | 按分类拆开的单文件，只想要央视就单独拿 `央视TV.txt` |
| `report.md` | 本次更新报告：存活率、各分类数量、最快的 15 条线路 |
| `stats.json` | 同上，机器可读 |

`live.txt` 现在长这样（标准 M3U，带 `#EXTM3U` 头）：

```
#EXTM3U
#EXTINF:-1 tvg-id="CCTV1" tvg-name="CCTV-1" tvg-logo="http://xxx/CCTV-1.png" group-title="央视TV",CCTV-1
http://xxx/live/cctv1.m3u8
#EXTINF:-1 tvg-id="CCTV13" tvg-name="CCTV-13" tvg-logo="http://xxx/CCTV-13.png" group-title="央视TV",CCTV-13
http://xxx/live/cctv13.m3u8
```

字段说明：`tvg-id` 供 EPG 匹配（纯中文台名会省略该属性），`tvg-name` 显示名，
`tvg-logo` 台标，`group-title` 分类名。同一频道的备用源会自动加「备用2」后缀，避免播放器里出现重名。

**想换回旧的 `分组,#genre#` 格式**：改 `config.yaml` 里的 `output.live_txt_format: txt` 即可，不用动代码。

---

## 三、放进你自己的 GitHub 仓库

### 方法 A：网页上传（不用装 git）

1. 打开你的仓库 → `Add file` → `Upload files`。
2. 把 **`iptv-collector` 目录里的所有东西**拖进去（`collector.py`、`config.yaml`、`requirements.txt`、`run.bat`、`README.md`）。
3. 再把 `.github/workflows/update-live.yml` 一起上传 —— 注意网页上传**会保留目录结构**，只要把 `.github` 文件夹一起拖进去即可。
4. Commit。

> 关键：`collector.py`、`config.yaml`、`requirements.txt` 必须放在**仓库根目录**，
> workflow 里的 `python collector.py` 和 `pip install -r requirements.txt` 是按根目录写的。

### 方法 B：命令行

```bash
# 在你的仓库目录里
git clone https://github.com/你的用户名/你的仓库.git
cd 你的仓库

# 把 iptv-collector 里的文件拷进来（含 .github 隐藏目录）
cp -r /path/to/iptv-collector/* .
cp -r /path/to/iptv-collector/.github .

git add -A
git commit -m "feat: 加入直播源自动采集"
git push
```

---

## 四、每天自动更新（两种方案）

### 方案 A：Windows 计划任务 —— 推荐

**为什么推荐**：测速必须从**你自己的网络**发起才准。国内 IPTV 源大量走运营商专网/地域鉴权，
在深圳家宽能跑的源，从海外机房去测基本全是超时。所以本机跑出来的 `live.txt` 质量最高。

1. 先在仓库目录里配好 git 凭据（能 `git push` 成功一次）：

```bash
git config user.name "你的名字"
git config user.email "你的邮箱"
# HTTPS 方式需要 Personal Access Token，SSH 方式需要配好 key
```

2. 手动跑一次确认没问题：

```bat
run.bat auto --push
```

3. 注册每天凌晨 3 点的计划任务（**路径换成你自己的**，注意保留 `auto`）：

```bat
schtasks /create /tn "IPTV直播源更新" /sc daily /st 03:00 /tr "\"C:\Users\Administrator\WorkBuddy\iptv-collector\run.bat\" auto --push"
```

`auto` 的作用是跑完不弹"按任意键继续"，否则计划任务会一直卡在那里。

取消：`schtasks /delete /tn "IPTV直播源更新" /f`

### 方案 B：GitHub Actions —— 全自动，不用开电脑

仓库里已经有 `.github/workflows/update-live.yml`，每天北京时间 01:30 自动跑并提交。需要两步启用：

1. **给 workflow 写权限**：仓库 → `Settings` → `Actions` → `General` → `Workflow permissions`
   → 选 **Read and write permissions** → Save。
2. **确认默认分支名**是 `main` 或 `master`（workflow 里两个都配了）。
3. 到 `Actions` 标签页，点 `更新直播源` → `Run workflow` 手动试跑一次。

**这个方案的代价**：Actions 跑在 GitHub 的海外机器上，测国内源会误杀一批（表现为结果偏少，
央视、体育、港澳台尤其明显）。它适合"我一周不开电脑也要有更新"，不适合追求源最多最稳。

> 最实用的组合：Actions 兜底每天跑；你有空时本地 `run.bat --push` 覆盖一版高质量的。

---

## 五、配置怎么改（`config.yaml`）

| 配置项 | 默认 | 说明 |
| --- | --- | --- |
| `sources` | 15 个 | 源列表。失效的把 `enabled` 改 `false`，想加就加 `name` + `url`，m3u/txt 自动识别 |
| `filter.resolution_mode` | `prefer` | `strict` 只留标注 1080P/4K；`prefer` 优先但不排斥未标注；`off` 不筛 |
| `filter.drop_geo_blocked` | `true` | 丢掉标了 `[Geo-blocked]` 的地区锁源 |
| `filter.exclude_vod_files` | `true` | 丢掉 `.mp4` 直链（短视频、回放冒充直播） |
| `filter.low_priority_domains` | 虎牙/斗鱼等 | 这类个人轮播源排序靠后（不删除） |
| `probe.min_kbps` | 300 | 通用速度门槛，单位 KB/s（300 ≈ 2.4Mbps）。结果太少就调小 |
| `probe.min_kbps_by_res` | 4K 1500 / 1080P 500 | 按分辨率分档 |
| `probe.stream_ratio` | 0.85 | 分片下载耗时 ≤ 分片时长×0.85 就算"跟得上不卡"，低码率源靠这条活下来 |
| `probe.workers` | 64 | 并发。家宽 200M 以上可以调到 96~128 |
| `probe.max_total` | 1500 | 单次最多测多少源，控制总耗时 |
| `output.max_sources_per_channel` | 2 | 同一频道保留几条备用线路 |
| `categories` | — | 分类规则，**从上往下匹配，命中即停**，顺序很重要 |

### 分类顺序为什么重要

`CCTV-5` 同时含「CCTV」和「体育」，谁在前面就归谁。当前顺序是：

```
NBA直播 → 体育频道 → 电影频道 → 少儿动画 → 纪录科教 → 央视TV
→ 各省卫视 → 港澳台 → 日本 → 韩国 → 其他境外 → 音乐 → 地方台 → 其他
```

所以 `CCTV-5` 进体育、`CCTV-6` 进电影、其余 CCTV 进央视 —— 这是刻意的。
想让所有 CCTV 都归到「央视TV」，就把「央视TV」挪到体育前面。

`各省卫视` 只认「卫视」两个字。**不要往里面加省份名**（比如「广东」），否则广东体育、
广东珠江、广东新闻全会被当成卫视 —— 这是最容易踩的坑。

---

## 六、常见问题

**Q：跑出来只有几十条，太少了。**
先看日志里的「失败原因」。如果大量「读取超时」，是网络问题（换网络环境/关代理再试）。
如果大量「HTTP 404」，是上游源本身挂了，等上游更新。也可以把 `probe.min_kbps` 从 300 调到 200 试试。

**Q：央视一个都没有。**
国内 CCTV 源大多需要运营商网络鉴权，海外/机房 IP 基本全挂。在你家宽上跑会明显好于在服务器上跑。

**Q：想要纯 4K。**
`python collector.py --mode strict`，或者把 `resolution_mode` 改成 `strict`。
注意严格模式下 `min_kbps_by_res.4K` 是 1500KB/s（约 12Mbps），家宽不够会全被筛掉，按需调低。

**Q：源能播但很卡。**
说明测速时它刚好通畅。`max_sources_per_channel` 改成 3，播放器里换着试。

**Q：怎么加自己的源？**
`config.yaml` 的 `sources` 里加一条：
```yaml
  - name: 我自己的源
    url: https://raw.githubusercontent.com/xxx/yyy/main/live.m3u
```
m3u 和 `分组,#genre#` 两种 txt 格式都支持。

**Q：能不能不测速只采集？**
`python collector.py --no-probe`，10 秒出全量 2600+ 条，但里面死链很多。

---

## 七、说明

- 采集的都是第三方公开分享的源，稳定性取决于上游，本工具只做筛选和整理。
- 直播源涉及版权，请自行确认使用场景的合规性。
- 上游源随时可能失效，`sources` 列表建议每季度检查一次，把 `enabled: false` 的清理掉、补几个新的。
