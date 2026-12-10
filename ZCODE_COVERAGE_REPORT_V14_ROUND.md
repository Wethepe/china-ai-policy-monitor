# 第十四轮信源扩展报告（2026-11-16）

代理关闭后的攻坚轮。**141 → 145 登记，新增 4 个可用源 + 1 个通用爬虫（jpaas_api）**。
湖南工信 API 逆向成功——**人工智能OPC创新发展指导意见**等高质量政策入池。

## 一、新增源

| 系统 | 新增 | 方式 | AI 样本 |
|---|---|---|---|
| 工信 | 湖南工信厅-文件通知 | api.hunan.gov.cn 逆向（json_api） | **《湖南省促进人工智能OPC创新发展的指导意见》**、智能机器人产业链链主认定、智能机器人融资需求征集 |
| 发改 | 浙江发改委-通知公告 | **jpaas_api 新爬虫** | 智能电网国家科技重大专项申报 |
| 财政 | 浙江财政厅-通知公告 | jpaas_api | — |
| 财政 | 广东财政厅-政策文件/通知公告 ×2 | html_list | 车船税优惠/学生资助办法 |

累计：发改 **13** 省市、工信 **25** 省市、财政 **6** 省市。

## 二、技术突破

1. **jpaas_api 爬虫**（浙江全省自研 CMS 通用钥匙）：栏目壳页 `<script>` 的 queryData 属性携带 webId/tplSetId/pageId → `GET /api-gateway/jpaas-publish-server/front/page/build/unit` 返回 html 片段 → 复用 html_list 解析。浙江财政/发改委一次打通，**浙江其余省厅全部可复用**
2. **湖南架构**（同江西）：`api.hunan.gov.cn/search/common/search/{channelId}`，list_all.js 中逆向。两个增强进 json_api：
   - `publishedTime` 毫秒时间戳 → YYYY-MM-DD
   - `url_origin` 显式回源（API 域名 ≠ 文章域名）
   - `extra.timeout` 自定义超时 + 3 次重试（湖南服务端偶发截断）
   - verify 收口到 settings.http_verify()（对抗测试要求）
3. 湖南站 TLS 拒绝 requests 但 curl 可通——逆向接口后走 HTTP API 无此问题

## 三、batch 27 证据

5 新源 67 条全部入池。242 测试通过（含修复的 verify 收口违规）。

## 四、仍未通（如实）

| 站点 | 状态 |
|---|---|
| 广东工信 gd.gdiid / 海南工信 iit / 安徽发改 fgw.ah | TCP 连不上（无代理也 ConnectionError——疑似本机网络对部分南方节点路由问题） |
| 山东发改 | 403 WAF |
| 湖南发改 | TLS 拒绝 requests（同湖南工信站，可用同款 channelId API 逆向——下轮做） |
| 浙江发改委 zcwj 栏 | 壳页无 queryData（子栏 pageId 待挖） |

## 五、数据局系统遗留

本轮聚焦发改/工信/财政（用户指定），数据局 11 省待域名逐一发现（各省门户导航扫描法可行，但多数门户本身连不上）。已接入：国家局、重庆、贵州、天津、云南。

## 六、下轮建议

1. 湖南发改 channelId 逆向（5 分钟，同款钥匙）
2. 浙江其余省厅批量接入（jpaas 一把钥匙开全省：经信厅已知 col1229129258 → 换 jpaas 可提数据质量）
3. 广东/海南/安徽换网络环境（手机热点测试可定位是否运营商路由）
4. 数据局域名批量发现脚本（省门户导航扫描自动化）
