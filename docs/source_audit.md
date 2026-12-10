# 来源审计报告（source_audit）

核验时间：2026-10-16
核验工具：`python -m src.cli verify`（逐源实测：栏目可访问、标题≥5条、日期、详情链接、解析质量）
核验结果数据：`data/source_verification.json`、`data/verify_batch.json`

## 一、总体结论

| 状态 | 数量 | 说明 |
|------|-----|------|
| verified 已核验可用 | 25 | 已启用，正常采集 |
| partial 部分可用 | 2 | 列表可读但需浏览器渲染，暂禁用 |
| failed 暂不可用 | 29 | URL 404 / SSL失败 / JS动态列表，如实禁用 |

56个登记来源覆盖：中央10部门 + 45个监控地区中的26个（含深圳登记但TLS失败）。

## 二、已核验可用来源（25个，全部启用）

### 中央（9）
| source_id | 栏目 | 方式 | 核验要点 |
|-----------|------|------|---------|
| CN-GOV-ZCWJK | 国务院政策文件库 | gov_api | POST接口按时间排序返回最新20条/页，覆盖国务院及部委文件，含puborg/summary |
| CN-NDRC-ZCFB | 发改委-政策发布-通知 | html_list | ul.u-list静态列表，46条/页 |
| CN-MIIT-WJFB | 工信部-政策文件-文件发布 | miit_api | search-front-server JSON API，含docnumber与正文content |
| CN-MOST-FGZC | 科技部-法规政策 | html_list | 静态列表 |
| CN-NDA-ZCFB | 国家数据局-政策发布 | html_list | 静态列表 |
| CN-CAC-ZCFG | 网信办-政策法规 | html_list | 静态列表（法律/法规/规章子栏） |
| CN-PBC-GJTJ | 人民银行-沟通交流 | html_list | 央行政策发布实际渠道 |
| CN-NFRA-ZCFG | 金融监管总局-规章规范性文件 | nfra_api | cbircweb JSON API + 详情docClob直出正文 |
| CN-CSRC-GFXWJ | 证监会-规范性文件 | html_list | .tab-list容器，31条带日期 |

### 地方（16）
| source_id | 栏目 | 方式 | 备注 |
|-----------|------|------|------|
| BJ-ZFWJ | 北京-市政府文件 | html_list | li带日期，346条/首页 |
| SH-ZCPT | 上海统一政策发布平台 | shanghai_api | gwk API含文号/机构/正文txt/附件 |
| GD-YF / GD-YFB | 广东-粤府/粤办函 | html_list | .viewList表格结构，20条/页 |
| ZJ-FGWJ | 浙江-法规文件 | html_list | 41条近期文件 |
| JS-ZCWJ | 江苏-政策文件 | jpage_dataproxy | 大汉版通dataproxy XML接口 |
| TJ-ZFWJ | 天津-政务公开聚合 | html_list | 94条带日期 |
| HEB-ZFWJ | 河北-政府文件 | html_list | 首页真实链接探测 |
| SX-ZFWJ | 山西-政府文件 | html_list | .common-textnews-list |
| LN-ZFWJ | 辽宁-政府文件 | html_list | div.tabconl多容器聚合 |
| HLJ-ZFWJ | 黑龙江-政策文件库 | html_list | 检索页静态渲染 |
| AH-ZFWJ | 安徽-政府文件 | html_list | 专栏list接口式URL |
| FJ-ZFWJ | 福建-最新文件 | html_list | .gl_list |
| SC-ZFWJ | 四川-政策文件 | html_list | list_ft.shtml |
| YN-ZFWJ | 云南-最新文件 | html_list | |
| XM-ZFWJ | 厦门-最新文件 | html_list | |

## 三、暂不可用来源及真实原因（29，全部如实禁用）

### A. 本机网络/SSL问题（3）——非网站问题，换环境可恢复
- **SZ-ZFWJ 深圳**：www.sz.gov.cn TLS握手失败（BAD_ECPOINT），已尝试legacy cipher降级无效。
- SD-ZFWJ 山东 / HUN-ZFWJ 湖南 / GX-ZFWJ 广西 / WX-ZFWJ 无锡：SSLError；QH-ZFWJ 青海：ProxyError。

### B. 栏目列表为JS动态渲染（需浏览器方案，Phase 4）（主要）
武汉（政策文件库/规范性文件统一平台均为SPA）、内蒙古、海南（页面200但列表JS加载）、
河南（5KB JS壳）、西藏（58KB但无静态列表）、陕西（311B跳转壳）、甘肃/成都（412）、
大连、青岛（403）、广州、南京、杭州、苏州（搜索式目录）、合肥、贵州、重庆、新疆、
宁波（1.6KB壳）、吉林、湖北（412）、江西（1.2MB壳+JS接口）、常州。

处理建议：接入 Playwright/browser-use 渲染采集，或逐站逆向JSON接口（上海/江苏/工信部
均是通过逆向接口实现的，其余站点同理可行但工作量大，Phase 4逐步推进）。

### C. 待补充部门级来源
- 财政部通知公告（CN-MOF-TZGG）：页面可访问但无静态日期列表，且财政部正式文件多经
  国务院政策文件库渠道覆盖，优先级低。

## 四、覆盖情况说明

- 25个可用来源 + 国务院文件库的部委聚合 => 当前实际可监控：中央10部门发文 + 15个地区。
- 未通过核验的29个地区来源**未启用、未声称已采集**；数据库中无这些地区的伪造数据。
- 深圳为Pilot范围，因本机TLS问题暂缺，恢复后执行 `python -m src.cli verify --region SZ` 重新核验即可。
