# -*- coding: utf-8 -*-
"""飞书通知模块（独立实现，无参考项目运行时依赖）。

- client.py  极简REST客户端：tenant_access_token + im/v1发消息，密钥绝不入日志；
- cards.py   政策监控CardKit 2.0卡片构造（每日A/B/待确认/异常四类）；
- targets.py 本地凭据配置加载（config/feishu_targets.local.yaml，git-ignore）。
"""
