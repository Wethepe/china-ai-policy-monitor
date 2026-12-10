/* AI产业政策简报 —— 静态阅读站点前端 v7
 *
 * 产品定位：可阅读、可发现、可检索的"AI产业政策简报与研究资料库"。
 * - 首页＝每日政策简报（编辑式内容流，无看板图表）；
 * - 政策库＝搜索与筛选（去后台化）；
 * - 详情页＝文章式阅读（单相关性标签、技术信息全部折叠）；
 * - 待处理/来源运行＝内部工具，收纳进"数据状态"下拉；
 * - 安全约束不变：textContent渲染（无XSS）、外链仅http/https、不伪造内容。
 */
(function () {
  "use strict";

  var app = document.getElementById("app");
  var cache = {};
  var dataDate = "";
  var SS_KEY = "policyListState.v7";

  /* ---------------- 基础工具 ---------------- */
  function fetchJSON(path) {
    if (cache[path]) return Promise.resolve(cache[path]);
    return fetch(path).then(function (r) {
      if (!r.ok) throw new Error("HTTP " + r.status + " " + path);
      return r.json();
    }).then(function (j) { cache[path] = j; return j; });
  }

  function el(tag, props) {
    var node = document.createElement(tag);
    props = props || {};
    Object.keys(props).forEach(function (k) {
      var v = props[k];
      if (v === null || v === undefined) return;
      if (k === "class") node.className = v;
      else if (k === "text") node.textContent = v;
      else if (k === "on") Object.keys(v).forEach(function (ev) {
        node.addEventListener(ev, v[ev]);
      });
      else node.setAttribute(k, v);
    });
    for (var i = 2; i < arguments.length; i++) {
      var c = arguments[i];
      if (c === null || c === undefined || c === false) continue;
      if (Array.isArray(c)) {
        c.forEach(function (cc) {
          if (cc === null || cc === undefined || cc === false) return;
          if (typeof cc === "string") node.appendChild(document.createTextNode(cc));
          else node.appendChild(cc);
        });
      }
      else if (typeof c === "string") node.appendChild(document.createTextNode(c));
      else node.appendChild(c);
    }
    return node;
  }

  function safeUrl(u) {
    var s = String(u || "").trim();
    return (/^https?:\/\//i.test(s)) ? s : "";
  }
  function fmtDateTime(v) { return v ? String(v).replace("T", " ") : "—"; }
  function shortDt(v) { return v ? String(v).slice(5, 16) : "—"; }
  function dateOrDash(v) { return v ? String(v).slice(0, 10) : "未知日期"; }
  function emptyBox(msg) { return el("div", { class: "empty", text: msg || "暂无数据" }); }
  function emptyInline(msg) {
    return el("div", { class: "empty-inline", text: msg });
  }
  function isFutureDate(d) { return !!(d && dataDate && d > dataDate); }
  function cmp(a, b) { return a < b ? -1 : (a > b ? 1 : 0); }
  function t(s) { return document.createTextNode(String(s)); }

  var BUCKET_BADGE = {
    A: ["b-A", "A类 · 直接相关"], B: ["b-B", "B类 · 重要间接相关"],
    review: ["b-pending", "待人工复核"], classify: ["b-pending", "分类待处理"],
    body_fail: ["b-fail", "正文提取失败"], dead: ["b-fail", "死信"],
    other: ["b-mute", "其他"]
  };
  var COMPLETENESS_LABEL = {
    complete: "正文完整", partial: "正文部分提取", summary_only: "仅摘要",
    attachment_failed: "附件提取失败", needs_ocr: "需OCR",
    text_truncated: "正文截断", incomplete: "正文不完整", unknown: "完整性未知"
  };
  var VERIF_BADGE = {
    verified: ["b-ok", "已验证"], trial: ["b-pending", "试运行"],
    failed: ["b-fail", "未覆盖"], unverified: ["b-mute", "未验证"]
  };
  var STABLE_LABEL = { yes: ["b-ok", "稳定"], no: ["b-fail", "不稳定"],
                       observing: ["b-pending", "观察中"] };
  var DOMAIN_FALLBACK = {
    "01": "技术研发与创新支持", "02": "算力与基础设施", "03": "科技金融与产业支持",
    "04": "数据资源与AI安全治理", "05": "AI+应用与技术扩散", "99": "综合"
  };
  /* 主题浏览显示名（04在简报语境下称"数据与安全治理"，03称"科技金融与产业支持"） */
  var TOPIC_NAMES = {
    "01": "技术研发与创新支持", "02": "算力与基础设施", "03": "科技金融与产业支持",
    "04": "数据与安全治理", "05": "AI+行业应用"
  };
  var DOM_COLORS = { "01": "var(--dom-01)", "02": "var(--dom-02)", "03": "var(--dom-03)",
                     "04": "var(--dom-04)", "05": "var(--dom-05)", "99": "var(--dom-99)" };

  function bucketBadge(bucket) {
    var m = BUCKET_BADGE[bucket] || BUCKET_BADGE.other;
    return el("span", { class: "badge " + m[0], text: m[1] });
  }
  function batchStatusLabel(s) {
    return { running: "进行中", done: "完成", partial_failed: "部分失败",
             failed: "失败" }[s] || s || "未知";
  }
  function batchStatusBadgeClass(s) {
    return s === "done" ? "b-ok" : (s === "running" ? "b-pending" : "b-fail");
  }
  function friendlyError(reason) {
    var r = String(reason || "");
    if (/time ?out|timed?out/i.test(r)) return "连接超时";
    if (/\b403\b/.test(r)) return "被拒绝访问（403）";
    if (/\b412\b/.test(r)) return "前置校验拦截（412）";
    if (/\b521\b/.test(r)) return "源站防护拦截（521）";
    if (/\b404\b/.test(r)) return "页面不存在（404）";
    if (/ssl|certificate/i.test(r)) return "连接失败（证书异常）";
    return "采集失败";
  }
  function domainBadgesLimited(rec, max) {
    var doms = rec.domains || [];
    var out = doms.slice(0, max).map(function (d) {
      return el("span", { class: "badge d-" + d.id, text: d.name });
    });
    if (doms.length > max) {
      out.push(el("span", { class: "badge b-mute more-count",
                            text: "+" + (doms.length - max) }));
    }
    return out;
  }
  function issuersLine(rec) {
    var iss = rec.issuers || [];
    if (!iss.length) return "发文机关待核验";
    var s = iss.slice(0, 2).join("、");
    if (iss.length > 2) s += " 等";
    return s;
  }

  /* 摘要与证据数据（详情JSON才携带，列表行展开时按需fetch并缓存） */
  function fetchDetail(id) { return fetchJSON("policies/" + id + ".json"); }

  /* ---------------- 路由 ---------------- */
  var routes = [
    { re: /^#\/$/, render: renderHome, nav: "home", cls: "container brief-container" },
    { re: /^#\/policies(\?.*)?$/, render: renderPolicies, nav: "policies", cls: "container lib-container" },
    { re: /^#\/policy\/(\d+)$/, render: renderDetail, nav: "policies", cls: "container article-container" },
    { re: /^#\/pending$/, render: renderPending, nav: "none", cls: "container lib-container" },
    { re: /^#\/sources$/, render: renderSources, nav: "none", cls: "container lib-container" },
    { re: /^#\/about$/, render: renderAbout, nav: "about", cls: "container article-container" }
  ];

  function router() {
    var hash = location.hash || "#/";
    var m = null, route = null;
    for (var i = 0; i < routes.length; i++) {
      m = hash.match(routes[i].re);
      if (m) { route = routes[i]; break; }
    }
    document.querySelectorAll("#nav a").forEach(function (a) {
      a.classList.toggle("active", a.getAttribute("data-nav") === (route && route.nav));
    });
    app.className = (route && route.cls) || "container";
    app.textContent = "";
    if (!route) {
      app.appendChild(el("div", { class: "empty", text: "页面不存在：" + hash }));
      return;
    }
    Promise.resolve(route.render(m)).catch(function (err) {
      app.textContent = "";
      app.appendChild(el("div", { class: "empty",
        text: "数据加载失败：" + err.message + "（请确认预览服务器已启动且站点由 build_policy_site 生成）" }));
    });
    /* 从首页进入政策库时不再恢复无关旧滚动位置：仅政策库内部导航保留 */
    if (route.nav !== "policies" || !sessionStorage.getItem("fromLib")) {
      try { if (hash !== "#/policies") sessionStorage.removeItem("keepScroll"); } catch (e) {}
    }
    try { sessionStorage.removeItem("fromLib"); } catch (e) {}
  }
  window.addEventListener("hashchange", router);

  function fetchManifest() {
    return fetchJSON("manifest.json").then(function (mf) {
      dataDate = mf.data_date || "";
      var c = cache["stats/summary.json"];
      return fetchJSON("stats/summary.json").then(function (sm) {
        updateStatusMenu(mf, sm);
        return mf;
      });
    });
  }

  /* 顶栏"数据状态"下拉内容（轻量，仅数字+入口） */
  function updateStatusMenu(mf, sm) {
    var box = document.getElementById("status-meta");
    if (!box) return;
    var c = sm.counts;
    box.textContent = "";
    box.appendChild(t("数据日期 " + sm.data_date + " · 更新于 " +
      fmtDateTime(mf.generated_at)));
    return fetchJSON("runs/latest.json").then(function (runs) {
      var nFail = (runs.stats && runs.stats.failed_sources) || 0;
      box.appendChild(el("div", { class: "status-meta-sub" }, [
        t("待人工核验 " + c.review_pending + " · 异常来源 " + nFail)
      ]));
    }).catch(function () {});
  }

  /* ================= 首页：每日政策简报 ================= */
  function renderHome() {
    return Promise.all([
      fetchManifest(),
      fetchJSON("stats/summary.json"),
      fetchJSON("runs/latest.json"),
      fetchJSON("policies/index.json")
    ]).then(function (data) {
      var mf = data[0], sm = data[1], runs = data[2], idx = data[3];
      var c = sm.counts;
      var frag = document.createDocumentFragment();
      var all = idx.policies || [];
      var highs = all.filter(function (p) { return p.bucket === "A"; });
      var bs = all.filter(function (p) { return p.bucket === "B"; });
      var nFail = (runs.stats && runs.stats.failed_sources) || 0;

      /* 导语（数据日期只出现一次；无异常时不显示状态行） */
      frag.appendChild(el("header", { class: "brief-head" }, [
        el("h1", { class: "page-title", text: "AI产业政策简报" }),
        el("p", { class: "brief-sub",
          text: "聚合全国人工智能产业政策，优先呈现直接影响技术研发、算力、数据与产业支持的正式文件。" }),
        el("p", { class: "brief-line" }, [
          t("A类高相关 " + c.included_a + " 条 · 近7日新增 " + c.included_a_7d +
            " 条 · 同期重要B类 " + c.included_b_7d + " 条 · 数据更新至 " + sm.data_date)
        ]),
        nFail > 0 ? el("p", { class: "status-line" }, [
          el("span", { class: "warn-dot", "aria-hidden": "true" }),
          t(nFail + " 个来源异常 · "),
          el("a", { href: "#/sources", text: "查看数据状态" })
        ]) : null
      ]));

      /* 桌面双栏主体：左主栏（A类+B类）；右侧浏览入口栏 */
      var layout = el("div", { class: "home-layout-v8" });
      var mainCol = el("div", { class: "home-main-v8" });
      var sideCol = el("aside", { class: "home-side-v8" });

      /* 重点政策（A类编辑式内容流，5-6条） */
      var sortedHighs = highs.slice().sort(function (a, b) {
        return cmp(b.first_seen_at || "0", a.first_seen_at || "0") ||
               cmp(b.published_at || "0", a.published_at || "0") ||
               cmp(b.id, a.id);
      });
      mainCol.appendChild(el("h2", { class: "section-title",
        text: "重点政策" }));
      if (!sortedHighs.length) {
        var eb = el("div", { class: "empty-inline" }, [t("暂无A类高相关政策。")]);
        eb.appendChild(el("a", { href: "#/policies", text: " 查看政策库 →" }));
        mainCol.appendChild(eb);
      } else {
        var flow = el("div", { class: "brief-flow" });
        sortedHighs.slice(0, 6).forEach(function (rec) {
          flow.appendChild(briefRow(rec));
        });
        mainCol.appendChild(flow);
        mainCol.appendChild(el("p", { class: "more-line" }, [
          el("a", { href: "#/policies?relevance=A",
            text: "查看全部" + highs.length + "条A类高相关政策 →" })
        ]));
      }

      /* 近期B类重要政策（默认折叠，弱样式；197是全量，不放在“近期”标题后） */
      var sortedBs = bs.slice().sort(function (a, b) {
        return cmp(b.first_seen_at || "0", a.first_seen_at || "0") || cmp(b.id, a.id);
      });
      var bFold = el("details", { class: "soft-fold b-fold" });
      bFold.appendChild(el("summary", { "aria-expanded": "false" }, [
        t("近期B类重要政策"),
        el("a", { class: "section-link", href: "#/policies?relevance=B",
          on: { click: function (ev) { ev.stopPropagation(); } },
          text: "　查看全部" + sortedBs.length + "条B类 →" })
      ]));
      bFold.addEventListener("toggle", function () {
        bFold.querySelector("summary").setAttribute("aria-expanded",
          bFold.open ? "true" : "false");
      });
      if (sortedBs.length) {
        var bList = el("div", { class: "b-mini-list" });
        sortedBs.slice(0, 5).forEach(function (p) {
          var oneDomain = (p.domains || [])[0];
          bList.appendChild(el("a", { class: "b-mini", href: "#/policy/" + p.id }, [
            el("span", { class: "b-mini-date", text: dateOrDash(p.published_at) }),
            el("span", { class: "b-mini-title", text: p.title }),
            el("span", { class: "b-mini-meta",
              text: (p.region ? p.region.name : "—") +
                    (oneDomain ? " · " + oneDomain.name : "") })
          ]));
        });
        bFold.appendChild(bList);
      } else {
        bFold.appendChild(el("div", { class: "stat-note", text: "暂无B类政策。" }));
      }
      mainCol.appendChild(bFold);

      /* ---- 右侧辅助栏：浏览入口（标题与主栏"重点政策"同基线，标题外置） ---- */
      /* 按主题：A类去重政策数（与政策库 domain+relevance=A 筛选口径完全一致） */
      var topicACount = {};
      highs.forEach(function (p) {
        var seen = {};
        (p.domains || []).forEach(function (d) {
          if (!seen[d.id]) { seen[d.id] = 1;
            topicACount[d.id] = (topicACount[d.id] || 0) + 1; } });
      });
      var sideCol = el("aside", { class: "home-side-v8" }, [
        el("h2", { class: "section-title side-heading",
                   text: "浏览入口" }),
        el("div", { class: "side-content" }, [
          el("div", { class: "side-sub", text: "按主题" }),
          el("nav", { class: "topic-rows", "aria-label": "按主题浏览" },
            Object.keys(TOPIC_NAMES).map(function (id) {
              return el("a", { class: "topic-row",
                href: "#/policies?relevance=A&domain=" + id }, [
                el("span", { class: "topic-row-name", text: TOPIC_NAMES[id] }),
                el("span", { class: "topic-row-count",
                  text: topicACount[id] ? "A类" + topicACount[id] : "A类0" }),
                el("span", { class: "topic-row-arrow", "aria-hidden": "true",
                             text: "→" })
              ]);
            })),
          el("div", { class: "side-sub", style: "margin-top:16px", text: "快速筛选" }),
          el("div", { class: "quick-grid" }, [
            el("a", { class: "quick-link",
              href: "#/policies?relevance=A&level=central" },
              [t("中央政策"), el("span", { class: "q-arrow", text: "→" })]),
            el("a", { class: "quick-link",
              href: "#/policies?relevance=A&level=province" },
              [t("省级政策"), el("span", { class: "q-arrow", text: "→" })]),
            el("a", { class: "quick-link",
              href: "#/policies?relevance=A&sort=pub_desc" },
              [t("最新发布"), el("span", { class: "q-arrow", text: "→" })]),
            el("a", { class: "quick-link",
              href: "#/policies?relevance=A&domain=03" },
              [t("申报与资金支持"), el("span", { class: "q-arrow", text: "→" })])
          ])
        ])
      ]);

      layout.appendChild(mainCol);
      layout.appendChild(sideCol);
      frag.appendChild(layout);

      /* 数据说明与统计口径（明确折叠入口，带箭头与aria） */
      var fold = el("details", { class: "soft-fold about-fold" });
      fold.appendChild(el("summary", { "aria-expanded": "false" },
        [t("数据说明与统计口径")]));
      fold.addEventListener("toggle", function () {
        fold.querySelector("summary").setAttribute("aria-expanded",
          fold.open ? "true" : "false");
      });
      fold.appendChild(el("p", { class: "page-sub", style: "margin:0 0 8px",
        text: "本站为静态只读快照，由 build_policy_site 从政策数据库生成；" +
              "A类为高相关直接政策，B类为重要间接相关政策；其余处理阶段记录见数据核验。" }));
      var concept = el("table", { class: "concept" });
      concept.appendChild(el("tr", null, [
        el("th", { text: "口径" }), el("th", { text: "含义" }), el("th", { text: "数量" })
      ]));
      [["发现记录", "采集器发现的全部条目（含初筛排除）", c.discovered_total],
       ["政策候选", "初筛为candidate/uncertain且未处理完成", c.candidates_pending],
       ["A类·高相关", "LLM判定直接相关并收录", c.included_a],
       ["B类·重要间接相关", "LLM判定重要间接相关并收录", c.included_b],
       ["待人工核验", "分类存疑或要求复核", c.review_pending]
      ].forEach(function (row) {
        concept.appendChild(el("tr", null, [
          el("td", { text: row[0] }), el("td", { text: row[1] }),
          el("td", { class: "num", text: String(row[2]) })
        ]));
      });
      fold.appendChild(el("div", { class: "table-scroll" }, [concept]));
      frag.appendChild(fold);

      var footerMeta = document.getElementById("footer-meta");
      if (footerMeta) footerMeta.textContent =
        "数据日期 " + sm.data_date + " · 生成于 " + fmtDateTime(mf.generated_at) +
        " · 静态只读快照";
      app.appendChild(frag);
    });
  }

  /* 简报行：编辑式条目 + 可展开"摘要与政策证据" */
  function briefRow(rec) {
    var item = el("article", { class: "brief-item" }, [
      el("div", { class: "brief-item-head" }, [
        bucketBadge(rec.bucket),
        el("span", { class: "brief-date" }, [
          t(dateOrDash(rec.published_at)),
          isFutureDate(rec.published_at) ? el("span", {
            class: "badge b-fail date-anomaly", text: "日期疑似异常" }) : null
        ])
      ]),
      el("h3", { class: "brief-title" }, [
        el("a", { href: "#/policy/" + rec.id, text: rec.title })
      ]),
      el("p", { class: "brief-meta",
        text: (rec.region ? rec.region.name : "—") + " · " + issuersLine(rec) })
    ]);
    if (rec.reason) {
      item.appendChild(el("p", { class: "brief-reason" }, [
        el("strong", { text: "为什么值得关注：" }), t(rec.reason)
      ]));
    }
    /* 展开摘要与政策证据（按需fetch详情JSON）；领域徽章与展开钮同行省高度 */
    var fold = el("details", { class: "mini-fold" });
    fold.appendChild(el("summary", null, [
      el("span", { class: "foot-badges" }, domainBadgesLimited(rec, 2)),
      el("span", { class: "fold-cta", text: "展开摘要与政策证据" })
    ]));
    var foldBody = el("div", { class: "mini-fold-body", text: "加载中…" });
    fold.appendChild(foldBody);
    fold.addEventListener("toggle", function () {
      if (fold.open && foldBody.getAttribute("data-loaded") !== "1") {
        fetchDetail(rec.id).then(function (d) {
          foldBody.textContent = "";
          if (d.summary) {
            foldBody.appendChild(el("p", { class: "mini-summary", text: d.summary }));
          } else {
            foldBody.appendChild(el("p", { class: "mini-summary stat-note",
              text: "暂无政策摘要。" }));
          }
          var evs = (d.evidence || []).slice(0, 2);
          if (evs.length) {
            evs.forEach(function (e) {
              foldBody.appendChild(el("blockquote", { class: "mini-evidence" }, [
                el("span", { class: "ev-tag", text: "政策原文证据" }), t(e)
              ]));
            });
          } else {
            foldBody.appendChild(el("p", { class: "stat-note",
              text: "证据缺失：系统不生成替代证据。" }));
          }
          var u = safeUrl(d.official_url);
          if (u) foldBody.appendChild(el("a", { class: "detail-link",
            href: u, target: "_blank", rel: "noopener noreferrer",
            text: "打开官方原文 →" }));
          foldBody.setAttribute("data-loaded", "1");
        }).catch(function () {
          foldBody.textContent = "加载失败。";
        });
      }
    });
    item.appendChild(fold);
    return item;
  }

  /* ================= 政策库 ================= */
  var DEFAULT_STATE = { keyword: "", region: "", level: "", domains: {}, seg: "A",
                        dept: "", pubFrom: "", pubTo: "", seenFrom: "", seenTo: "",
                        completeness: "", needReview: false, sort: "rel",
                        page: 1 };
  var listState = JSON.parse(JSON.stringify(DEFAULT_STATE));
  var PAGE_SIZE = 20;
  var controls = {};
  var filtersChangedHandler = null;

  function saveListState(scrollY) {
    try {
      sessionStorage.setItem(SS_KEY, JSON.stringify(
        { state: listState, scrollY: scrollY || 0 }));
    } catch (e) { /* 隐私模式下忽略 */ }
  }
  function loadListState() {
    try {
      var raw = sessionStorage.getItem(SS_KEY);
      if (!raw) return null;
      var obj = JSON.parse(raw);
      if (obj && obj.state && typeof obj.state === "object") return obj;
    } catch (e) { /* JSON损坏：忽略，回退默认状态 */ }
    return null;
  }
  function clearListState() {
    try { sessionStorage.removeItem(SS_KEY); } catch (e) { /* 忽略 */ }
  }

  function segMatches(p, seg) {
    if (seg === "A") return p.bucket === "A";
    if (seg === "B") return p.bucket === "B";
    if (seg === "all") return p.bucket === "A" || p.bucket === "B";
    return false;
  }

  /* ============ 筛选状态 <-> URL 参数 ============
   * 参数结构：#/policies?relevance=A&domain=01,02&level=central&sort=pub_desc&region=BJ&q=关键词
   * - relevance: A|B|all；domain: 主题ID逗号分隔；level: central|province|city；
   *   sort: rel|seen_desc|pub_desc|pub_asc；region: 地区ID；q: 关键词（URL编码）。
   * - hashchange 驱动渲染（前进/后退/分享/刷新均恢复）；异常参数安全回退默认。
   * - sessionStorage 仅存滚动位置；筛选状态唯一真源是URL。 */

  var SORT_KEYS = ["rel", "seen_desc", "pub_desc", "pub_asc"];
  var LEVEL_KEYS = ["central", "province", "city"];

  function stateToQuery(st) {
    var parts = [];
    if (["A", "B", "all"].indexOf(st.seg) >= 0 && st.seg !== DEFAULT_STATE.seg) {
      parts.push("relevance=" + st.seg); }
    var doms = Object.keys(st.domains || {}).filter(function (k) { return st.domains[k]; });
    if (doms.length) parts.push("domain=" + doms.join(","));
    if (st.level) parts.push("level=" + st.level);
    if (st.sort && st.sort !== DEFAULT_STATE.sort) parts.push("sort=" + st.sort);
    if (st.region) parts.push("region=" + encodeURIComponent(st.region));
    if (st.keyword) parts.push("q=" + encodeURIComponent(st.keyword));
    return parts.join("&");
  }

  function applyStateToUrl(replace) {
    var q = stateToQuery(listState);
    var target = "#/policies" + (q ? "?" + q : "");
    if (location.hash === target) return;
    try {
      if (replace) history.replaceState(null, "", target);
      else location.hash = target;
    } catch (e) { /* 环境不支持时忽略 */ }
  }

  function stateFromQuery() {
    /* 从URL重建listState；异常参数回退默认（不抛错、不产生空列表） */
    var fresh = JSON.parse(JSON.stringify(DEFAULT_STATE));
    var q = (location.hash.split("?")[1] || "");
    if (!q) return fresh;
    var params = {};
    q.split("&").forEach(function (kv) {
      var pair = kv.split("=");
      if (pair[0]) params[decodeURIComponent(pair[0])] = decodeURIComponent(pair[1] || "");
    });
    if (["A", "B", "all"].indexOf(params.relevance) >= 0) fresh.seg = params.relevance;
    if (params.domain) {
      params.domain.split(",").forEach(function (id) {
        if (DOMAIN_FALLBACK[id]) fresh.domains[id] = true; });
    }
    if (LEVEL_KEYS.indexOf(params.level) >= 0) fresh.level = params.level;
    if (SORT_KEYS.indexOf(params.sort) >= 0) fresh.sort = params.sort;
    if (params.region) {
      var rs = (cache["manifest.json"].facets || {}).regions || [];
      for (var i = 0; i < rs.length; i++) {
        if (rs[i].id === params.region) { fresh.region = params.region; break; } }
    }
    if (params.q) fresh.keyword = params.q.slice(0, 100);
    /* 保留非URL筛选（机关/完整性/核验/日期范围）的会话恢复 */
    var saved = loadListState();
    if (saved && saved.state) {
      ["dept", "completeness", "needReview", "pubFrom", "pubTo",
       "seenFrom", "seenTo"].forEach(function (k) {
        if (saved.state[k] !== undefined) fresh[k] = saved.state[k]; });
      fresh.page = saved.state.page || 1;
    }
    return fresh;
  }

  function renderPolicies() {
    return Promise.all([fetchManifest(), fetchJSON("policies/index.json")])
      .then(function (data) {
        var idx = data[1];
        var all = idx.policies || [];
        var counts = { A: 0, B: 0, all: 0 };
        all.forEach(function (p) {
          if (p.bucket === "A") { counts.A++; counts.all++; }
          else if (p.bucket === "B") { counts.B++; counts.all++; }
        });

        /* 状态唯一真源是URL：hashchange（含前进/后退/分享）重建listState */
        listState = stateFromQuery();
        var restoreY = 0;
        if (sessionStorage.getItem("keepScroll") === "1") {
          var sv = loadListState();
          if (sv) restoreY = sv.scrollY || 0;
        }
        try { sessionStorage.removeItem("keepScroll"); } catch (e) {}

        var frag = document.createDocumentFragment();
        frag.appendChild(el("h1", { class: "page-title", text: "政策库" }));
        frag.appendChild(el("p", { class: "page-sub",
          text: "浏览已正式收录的高相关和重要间接相关政策。" }));
        frag.appendChild(el("p", { class: "lib-count" },
          [t("A类高相关 " + counts.A + " 条 / 正式收录 " + counts.all + " 条")]));

        /* A/B分段切换 */
        var segs = [
          ["A", "A类·高相关", counts.A],
          ["B", "B类·重要间接相关", counts.B],
          ["all", "全部正式收录", counts.all]
        ];
        var tabBar = el("div", { class: "tabs", role: "tablist",
                                 "aria-label": "相关性切换" });
        segs.forEach(function (tb) {
          var b = el("button", { class: "tab", type: "button", role: "tab",
            "aria-selected": listState.seg === tb[0] ? "true" : "false" }, [
            t(tb[1]), el("span", { class: "tab-count", text: String(tb[2]) })
          ]);
          b.addEventListener("click", function () {
            listState.seg = tb[0];
            listState.page = 1;
            saveListState(0);
            applyStateToUrl(false);  /* hashchange 触发重渲染 */
          });
          tabBar.appendChild(b);
        });
        frag.appendChild(tabBar);

        frag.appendChild(buildFilterPanel());
        var chipsRow = el("div", { class: "chips-row" });
        frag.appendChild(chipsRow);

        var info = el("p", { class: "result-info", "aria-live": "polite" });
        frag.appendChild(el("div", { class: "list-toolbar" }, [info]));

        var resultList = el("div", { class: "brief-flow" });
        frag.appendChild(resultList);
        var pager = el("div", { class: "pager" });
        frag.appendChild(pager);

        function filtered() {
          var kw = listState.keyword.trim().toLowerCase();
          var domSel = Object.keys(listState.domains).filter(function (k) {
            return listState.domains[k]; });
          var out = all.filter(function (p) {
            if (!segMatches(p, listState.seg)) return false;
            if (kw && (p.title + " " + (p.issuers || []).join("") + " " +
                       (p.summary || "") + " " + (p.doc_number || "")
                       ).toLowerCase().indexOf(kw) < 0) return false;
            if (listState.region && (!p.region || p.region.id !== listState.region)) return false;
            if (listState.level && (!p.region || p.region.level !== listState.level)) return false;
            if (domSel.length) {
              var ids = (p.domains || []).map(function (d) { return d.id; });
              if (!domSel.every(function (d) { return ids.indexOf(d) >= 0; })) return false;
            }
            if (listState.dept && (p.issuers || []).indexOf(listState.dept) < 0) return false;
            if (listState.pubFrom && (p.published_at || "") < listState.pubFrom) return false;
            if (listState.pubTo && (p.published_at || "") > listState.pubTo) return false;
            var seen = (p.first_seen_at || "").slice(0, 10);
            if (listState.seenFrom && seen < listState.seenFrom) return false;
            if (listState.seenTo && seen > listState.seenTo) return false;
            if (listState.completeness &&
                (p.completeness || "unknown") !== listState.completeness) return false;
            if (listState.needReview && !p.needs_review) return false;
            return true;
          });
          var pubKey = function (p) {
            return isFutureDate(p.published_at) ? "0000-00-00" : (p.published_at || "0000-00-00"); };
          var relRank = function (p) { return p.bucket === "A" ? 0 : 1; };
          var sorters = {
            rel: function (a, b) {
              return relRank(a) - relRank(b) ||
                     cmp(b.first_seen_at || "0", a.first_seen_at || "0") ||
                     cmp(pubKey(b), pubKey(a)) || cmp(b.id, a.id); },
            seen_desc: function (a, b) { return cmp(b.first_seen_at || "0", a.first_seen_at || "0") || cmp(pubKey(b), pubKey(a)) || cmp(b.id, a.id); },
            pub_desc: function (a, b) { return cmp(pubKey(b), pubKey(a)) || cmp(b.id, a.id); },
            pub_asc: function (a, b) { return cmp(pubKey(a), pubKey(b)) || cmp(b.id, a.id); }
          };
          out.sort(sorters[listState.sort] || sorters.rel);
          return out;
        }

        function activeChips() {
          var chips = [];
          var segNames = { A: "A类·高相关", B: "B类·重要间接相关", all: "全部正式收录" };
          chips.push({ label: segNames[listState.seg] || listState.seg,
            clear: function () {}, locked: true });
          if (listState.keyword) chips.push({ label: "关键词：" + listState.keyword,
            clear: function () { listState.keyword = ""; if (controls.keyword) controls.keyword.value = ""; } });
          if (listState.region) chips.push({ label: "地区：" + regionName(listState.region),
            clear: function () { setControl("region", ""); } });
          Object.keys(listState.domains).forEach(function (id) {
            if (listState.domains[id]) chips.push({
              label: "主题：" + (TOPIC_NAMES[id] || DOMAIN_FALLBACK[id] || id),
              clear: function () { listState.domains[id] = false; syncDomainChips(); } });
          });
          if (listState.level) chips.push({ label: "层级：" + levelName(listState.level),
            clear: function () { setControl("level", ""); } });
          if (listState.dept) chips.push({ label: "机关：" + listState.dept,
            clear: function () { setControl("dept", ""); } });
          if (listState.completeness) chips.push({
            label: "完整性：" + (COMPLETENESS_LABEL[listState.completeness] || listState.completeness),
            clear: function () { setControl("completeness", ""); } });
          if (listState.needReview) chips.push({ label: "仅看需人工核验",
            clear: function () { listState.needReview = false;
              if (controls.needReview) controls.needReview.checked = false; } });
          [["pubFrom", "发布从"], ["pubTo", "发布至"], ["seenFrom", "发现从"],
           ["seenTo", "发现至"]].forEach(function (pair) {
            if (listState[pair[0]]) chips.push({
              label: pair[1] + "：" + listState[pair[0]],
              clear: function () { setControl(pair[0], ""); } });
          });
          return chips;
        }
        function regionName(id) {
          var rs = (cache["manifest.json"].facets || {}).regions || [];
          for (var i = 0; i < rs.length; i++) if (rs[i].id === id) return rs[i].name;
          return id;
        }
        function levelName(lv) {
          return { central: "中央", province: "省级", city: "市级" }[lv] || lv;
        }
        function setControl(key, value) {
          listState[key] = value;
          if (controls[key]) controls[key].value = value;
          onFiltersChanged();
        }
        function onFiltersChanged() {
          listState.page = 1;
          saveListState(0);
          applyStateToUrl(false);  /* 写URL；hashchange重渲染（前进后退同路径） */
        }
        function onFiltersChangedSilent() {
          /* 非URL筛选（机关/日期/核验）变更：不写URL，直接重绘 */
          listState.page = 1;
          saveListState(0);
          apply();
        }
        function syncDomainChips() {
          (controls.domainButtons || []).forEach(function (b) {
            var id = b.getAttribute("data-domain");
            b.setAttribute("aria-pressed", listState.domains[id] ? "true" : "false");
            b.className = "domain-chip" + (listState.domains[id] ? " on-" + id : "");
          });
          onFiltersChanged();  /* domain属于URL参数 */
        }

        function drawChips() {
          chipsRow.textContent = "";
          var chips = activeChips().filter(function (c) { return !c.locked; });
          if (!chips.length) return;
          chipsRow.appendChild(el("span", { class: "chips-label", text: "已选条件：" }));
          chips.forEach(function (ch) {
            chipsRow.appendChild(el("button", { class: "chip", type: "button",
              text: ch.label + " ×", on: { click: function () { ch.clear(); } } }));
          });
          chipsRow.appendChild(el("button", { class: "chip chip-clear", type: "button",
            text: "一键清除", on: { click: function () {
              var keepSeg = listState.seg;
              listState = JSON.parse(JSON.stringify(DEFAULT_STATE));
              listState.seg = keepSeg;
              Object.keys(controls).forEach(function (k) {
                if (k === "domainButtons") return;
                if (controls[k] && controls[k].tagName === "INPUT" &&
                    controls[k].type === "checkbox") controls[k].checked = false;
                else if (controls[k]) controls[k].value = "";
              });
              if (controls.sort) controls.sort.value = "rel";
              clearListState();
              /* 同步移除URL全部筛选参数（保留当前relevance分段） */
              applyStateToUrl(false);
            } } }));
        }

        function drawPager(total) {
          pager.textContent = "";
          var pages = Math.max(1, Math.ceil(total / PAGE_SIZE));
          if (pages <= 1) return;
          var prev = el("button", { class: "btn small", type: "button", text: "← 上一页" });
          if (listState.page <= 1) prev.style.visibility = "hidden";
          prev.addEventListener("click", function () { goToPage(listState.page - 1); });
          var next = el("button", { class: "btn small", type: "button", text: "下一页 →" });
          if (listState.page >= pages) next.style.visibility = "hidden";
          next.addEventListener("click", function () { goToPage(listState.page + 1); });
          pager.appendChild(prev);
          pager.appendChild(el("span", { class: "page-info",
            text: "第 " + listState.page + " / " + pages + " 页 · 共 " + total + " 条" }));
          pager.appendChild(next);
        }
        function goToPage(n) {
          listState.page = Math.max(1, n);
          saveListState(0);
          apply();
          var tb = document.querySelector(".list-toolbar");
          if (tb) window.scrollTo({ top: tb.offsetTop - 80, behavior: "auto" });
        }

        function apply() {
          var rows = filtered();
          resultList.textContent = "";
          var start = (listState.page - 1) * PAGE_SIZE;
          var slice = rows.slice(start, start + PAGE_SIZE);
          info.textContent = "共 " + rows.length + " 条" +
            (rows.length ? "，第 " + listState.page + " 页" : "");
          if (!rows.length) resultList.appendChild(emptyBox("暂无数据（请调整筛选条件）"));
          slice.forEach(function (rec) { resultList.appendChild(libRow(rec)); });
          drawPager(rows.length);
          drawChips();
          tabBar.querySelectorAll(".tab").forEach(function (b, i) {
            b.setAttribute("aria-selected", segs[i][0] === listState.seg ? "true" : "false"); });
        }

        /* 政策库内点击进详情前标记保留滚动 */
        resultList.addEventListener("click", function (ev) {
          var a = ev.target.closest ? ev.target.closest("a") : null;
          if (a && a.getAttribute("href") &&
              a.getAttribute("href").indexOf("#/policy/") === 0) {
            saveListState(window.scrollY);
            try { sessionStorage.setItem("keepScroll", "1"); } catch (e) {}
          }
        });

        if (filtersChangedHandler) app.removeEventListener("filters-changed", filtersChangedHandler);
        filtersChangedHandler = function () { apply(); };
        app.addEventListener("filters-changed", filtersChangedHandler);
        app.textContent = "";
        app.appendChild(frag);
        apply();
        if (restoreY > 0) setTimeout(function () { window.scrollTo(0, restoreY); }, 0);
      });
  }

  /* 政策库行：与首页一致的编辑式结构（含一行摘要） */
  function libRow(rec) {
    var official = rec.bucket === "A" || rec.bucket === "B";
    var item = el("article", { class: "brief-item" }, [
      el("div", { class: "brief-item-head" }, [
        bucketBadge(rec.bucket),
        el("span", { class: "brief-date" }, [
          t(dateOrDash(rec.published_at)),
          isFutureDate(rec.published_at) ? el("span", {
            class: "badge b-fail date-anomaly", text: "日期疑似异常" }) : null
        ])
      ]),
      el("h3", { class: "brief-title" }, [
        el("a", { href: "#/policy/" + rec.id, text: rec.title })
      ]),
      el("p", { class: "brief-meta",
        text: (rec.region ? rec.region.name : "—") + " · " + issuersLine(rec) })
    ]);
    if (official) {
      if (rec.summary) {
        item.appendChild(el("p", { class: "brief-summary", text: rec.summary }));
      }
      if (rec.reason && rec.reason !== rec.summary) {
        item.appendChild(el("p", { class: "brief-reason" }, [
          el("strong", { text: "为什么值得关注：" }), t(rec.reason)
        ]));
      }
    } else {
      var reason = rec.pending_reason || "";
      if (reason) item.appendChild(el("p", { class: "brief-reason pending-text" }, [
        el("strong", { text: (rec.needs_review || rec.bucket === "review") ?
          "需人工核验：" : "待处理原因：" }), t(reason)
      ]));
    }
    item.appendChild(el("div", { class: "brief-foot" }, [
      el("div", { class: "foot-badges" }, domainBadgesLimited(rec, 2))
    ]));
    return item;
  }

  function buildFilterPanel() {
    controls = {};
    function sel(key, options, defaultValue) {
      var s = el("select", null, options.map(function (o) {
        return el("option", { value: o[0], text: o[1] });
      }));
      s.value = defaultValue;
      controls[key] = s;
      return s;
    }
    function input(key, attrs) {
      var i = el("input", attrs);
      controls[key] = i;
      return i;
    }
    function restore(key, node) {
      var v = listState[key];
      if (v === undefined || v === null) return;
      if (node.type === "checkbox") node.checked = !!v;
      else if (typeof v === "string" && v) node.value = v;
    }

    var regionSel = sel("region", [["", "全部地区"]].concat(
      ((cache["manifest.json"].facets || {}).regions || []).map(function (r) {
        return [r.id, r.name]; })), "");
    var sortSel = sel("sort", [
      ["rel", "相关性优先"], ["seen_desc", "首次发现最新"],
      ["pub_desc", "发布日期最新"], ["pub_asc", "发布日期最早"]
    ], "rel");
    var kwInput = input("keyword",
      { type: "search", placeholder: "搜索政策标题、机关或文号" });

    var domainChips = el("div", { class: "domain-filter", role: "group",
                                  "aria-label": "主题多选筛选" });
    var domains = cache["manifest.json"].domains || DOMAIN_FALLBACK;
    Object.keys(domains).forEach(function (id) {
      if (id === "99") return;  /* 综合不作为主题入口 */
      var on = !!listState.domains[id];
      var b = el("button", { class: "domain-chip" + (on ? " on-" + id : ""),
        type: "button", "data-domain": id,
        "aria-pressed": on ? "true" : "false",
        text: TOPIC_NAMES[id] || domains[id] });
      b.addEventListener("click", function () {
        listState.domains[id] = !listState.domains[id];
        listState.page = 1;
        saveListState(0);
        applyStateToUrl(false);  /* domain属于URL参数，hashchange重渲染 */
      });
      domainChips.appendChild(b);
    });
    controls.domainButtons = Array.prototype.slice.call(
      domainChips.querySelectorAll("button"));

    var levelSel = sel("level", [["", "全部层级"], ["central", "中央"],
                                 ["province", "省级"], ["city", "市级"]], "");
    var deptSel = sel("dept", [["", "全部发文机关"]].concat(
      ((cache["manifest.json"].facets || {}).departments || []).slice(0, 200).map(function (d) {
        return [d.name, d.name + "（" + d.count + "）"]; })), "");
    var compSel = sel("completeness", [["", "全部完整性"]]
      .concat(Object.keys(COMPLETENESS_LABEL).map(function (k) {
        return [k, COMPLETENESS_LABEL[k]]; })), "");
    var pubFrom = input("pubFrom", { type: "date" }), pubTo = input("pubTo", { type: "date" });
    var seenFrom = input("seenFrom", { type: "date" }), seenTo = input("seenTo", { type: "date" });
    var reviewChk = input("needReview", { type: "checkbox" });
    var reviewId = "chk-need-review";
    reviewChk.id = reviewId;

    function bind(node, key, prop, urlDriven) {
      var ev = (node.tagName === "SELECT" || node.type === "date" ||
                node.type === "checkbox") ? "change" : "input";
      node.addEventListener(ev, function () {
        listState[key] = prop ? node[prop] : node.value;
        listState.page = 1;
        saveListState(0);
        if (urlDriven) applyStateToUrl(false);      /* hashchange重渲染 */
        else app.dispatchEvent(new CustomEvent("filters-changed")); /* 直接重绘 */
      });
    }
    /* URL筛选（刷新/分享/前进后退可恢复） */
    bind(kwInput, "keyword", null, true); bind(regionSel, "region", null, true);
    bind(sortSel, "sort", null, true); bind(levelSel, "level", null, true);
    /* 会话级筛选（机关/完整性/日期/核验） */
    bind(deptSel, "dept"); bind(pubFrom, "pubFrom");
    bind(pubTo, "pubTo"); bind(seenFrom, "seenFrom"); bind(seenTo, "seenTo");
    bind(compSel, "completeness"); bind(reviewChk, "needReview", "checked");
    ["keyword", "region", "sort", "level", "dept", "completeness",
     "pubFrom", "pubTo", "seenFrom", "seenTo"].forEach(function (k) {
      restore(k, controls[k]); });
    reviewChk.checked = !!listState.needReview;

    /* 更多筛选（低频，默认折叠） */
    var advancedBody = el("div", { class: "filter-grid", id: "advanced-filters",
                                   style: "display:none" }, [
      el("div", { class: "field" }, [el("label", { text: "发布日期范围" }),
        el("div", { class: "date-pair" }, [pubFrom, pubTo])]),
      el("div", { class: "field" }, [el("label", { text: "发文机关" }), deptSel]),
      el("div", { class: "field" }, [el("label", { text: "正文完整性" }), compSel]),
      el("div", { class: "field" }, [el("label", { text: "首次发现日期范围" }),
        el("div", { class: "date-pair" }, [seenFrom, seenTo])]),
      el("div", { class: "field" }, [el("label", { text: "人工核验" }),
        el("label", { class: "check-inline", for: reviewId },
           [reviewChk, "仅看需人工核验"])])
    ]);
    var advBtn = el("button", { class: "btn link-btn", type: "button",
      "aria-expanded": "false", "aria-controls": "advanced-filters",
      text: "更多筛选 ▾" });
    advBtn.addEventListener("click", function () {
      var open = advancedBody.style.display !== "none";
      advancedBody.style.display = open ? "none" : "";
      advBtn.setAttribute("aria-expanded", open ? "false" : "true");
      advBtn.textContent = open ? "更多筛选 ▾" : "更多筛选 ▴";
    });

    var domainField = el("div", { class: "field" }, [
      el("label", { text: "主题（可多选，联合筛选）" }), domainChips]);
    var secondRow = el("div", { class: "filter-second" }, [domainField, advBtn]);

    /* 搜索优先：第一行搜索占最大宽度 */
    return el("div", { class: "filter-panel flat" }, [
      el("div", { class: "filter-grid search-first" }, [
        el("div", { class: "field field-search" },
           [el("label", { text: "关键词搜索" }), kwInput]),
        el("div", { class: "field" }, [el("label", { text: "地区" }), regionSel]),
        el("div", { class: "field" }, [el("label", { text: "行政层级" }), levelSel]),
        el("div", { class: "field" }, [el("label", { text: "排序" }), sortSel])
      ]),
      secondRow,
      advancedBody
    ]);
  }

  /* ================= 详情页：文章式阅读 ================= */
  function renderDetail(m) {
    var id = m[1];
    return Promise.all([fetchManifest(), fetchDetail(id)])
      .then(function (data) {
        var p = data[1];
        var frag = document.createDocumentFragment();
        frag.appendChild(el("p", { class: "back-link" }, [
          el("a", { href: "#/policies", text: "← 返回政策库" })
        ]));

        var article = el("article", { class: "article" });

        /* 标签区：单一相关性标签 + 领域标签 */
        var badges = [bucketBadge(p.bucket)].concat(
          (p.domains || []).slice(0, 3).map(function (d) {
            return el("span", { class: "badge d-" + d.id, text: d.name }); }));
        if (isFutureDate(p.published_at)) {
          badges.push(el("span", { class: "badge b-fail", text: "日期疑似异常" }));
        }
        article.appendChild(el("div", { class: "article-badges" }, badges));

        /* 标题 */
        article.appendChild(el("h1", { class: "article-title", text: p.title }));

        /* 元信息行 */
        var levelName = { central: "中央", province: "省级", city: "市级",
                          unknown: "未知" }[p.region && p.region.level] || "—";
        article.appendChild(el("p", { class: "article-meta" }, [
          t(dateOrDash(p.published_at) + " · " +
            (p.region ? p.region.name : "—") + " · " + levelName + " · " +
            issuersLine(p) +
            (p.doc_number ? " · " + p.doc_number : ""))
        ]));

        /* 为什么值得关注（轻微强调背景） */
        if (p.reason) {
          article.appendChild(el("div", { class: "why-block" }, [
            el("h2", { class: "why-title", text: "为什么值得关注" }),
            el("p", { class: "why-text", text: p.reason })
          ]));
        }

        /* 政策摘要（文章段落） */
        if (p.summary) {
          article.appendChild(el("h2", { class: "section-title", text: "政策摘要" }));
          article.appendChild(el("p", { class: "article-p", text: p.summary }));
        }

        /* 政策原文证据（引用块，默认展示1-2条） */
        article.appendChild(el("h2", { class: "section-title", text: "政策原文证据" }));
        if (p.evidence && p.evidence.length) {
          p.evidence.slice(0, 2).forEach(function (e) {
            article.appendChild(el("blockquote", { class: "evidence" }, [
              el("span", { class: "ev-tag", text: "政策原文证据" }), t(e)
            ]));
          });
          if (p.evidence.length > 2) {
            var moreEv = el("details", { class: "mini-fold" });
            moreEv.appendChild(el("summary", {
              text: "展开其余 " + (p.evidence.length - 2) + " 条证据" }));
            p.evidence.slice(2).forEach(function (e) {
              moreEv.appendChild(el("blockquote", { class: "evidence" }, [
                el("span", { class: "ev-tag", text: "政策原文证据" }), t(e)
              ]));
            });
            article.appendChild(moreEv);
          }
        } else {
          article.appendChild(el("p", { class: "stat-note",
            text: "证据缺失：本条记录暂无LLM引用的原文证据，系统不生成替代证据。" }));
        }

        /* 官方原文入口 */
        var officialUrl = safeUrl(p.official_url);
        if (officialUrl) {
          article.appendChild(el("p", { class: "article-actions" }, [
            el("a", { class: "btn primary", href: officialUrl, target: "_blank",
              rel: "noopener noreferrer", text: "打开官方原文" })
          ]));
        }

        /* 完整正文（默认折叠，阅读排版） */
        if (p.full_text) {
          var ft = el("details", { class: "fulltext" });
          ft.appendChild(el("summary", { text: "展开完整正文（" +
            p.full_text.length + " 字）" }));
          ft.appendChild(el("div", { class: "fulltext-body", text: p.full_text }));
          ft.appendChild(el("button", { class: "btn small back-top", type: "button",
            text: "↑ 返回顶部", on: { click: function () { window.scrollTo(0, 0); } } }));
          article.appendChild(ft);
        }

        /* 分类与数据详情（全部技术信息，默认折叠） */
        var tech = el("details", { class: "soft-fold tech-fold" });
        tech.appendChild(el("summary", { text: "分类与数据详情" }));
        function di(label, value) {
          return el("div", { class: "di" }, [
            el("div", { class: "di-label", text: label }),
            el("div", { class: "di-value", text: value })
          ]);
        }
        var techBody = el("div", { class: "tech-body" }, [
          di("分类方式", p.classification_mode === "llm"
            ? "LLM分类（" + (p.classification_version || "版本未记录") + "）"
            : (p.classification_mode ? p.classification_mode : "未分类（LLM未处理）")),
          di("处理状态", p.status_label + (p.relevance ? " · 相关性 " + p.relevance : "")),
          di("正文完整性", COMPLETENESS_LABEL[p.completeness] || p.completeness),
          di("首次发现", fmtDateTime(p.first_seen_full || p.first_seen_at)),
          di("全部领域", (p.domains || []).map(function (d) {
            return d.name + (d.primary ? "·主" : ""); }).join("、") || "未分类"),
          di("标签", (p.tags || []).join("、") || "无"),
          di("附件状态", (p.attachments && p.attachments.length)
            ? p.attachments.length + " 个附件（" + p.attachments.map(function (a) {
                return (a.type || "未知类型") + (a.ok ? "·成功" : "·失败"); }).join("，") + "）"
            : "无记录"),
          di("原始机关提取（未核验）", (p.issuers_raw || []).join("、") || "无")
        ]);
        tech.appendChild(techBody);
        /* 发现来源 */
        if ((p.sources || []).length) {
          var srcList = el("div", { class: "tech-body" }, [
            el("div", { class: "di-label", text: "发现来源" })]);
          p.sources.forEach(function (s) {
            srcList.appendChild(el("div", { class: "di-value" },
              [t(s.column + "（" + s.source_key + "）· " + shortDt(s.discovered_at) +
                (safeUrl(s.discovered_url) ? " · " : "") ),
              safeUrl(s.discovered_url) ? el("a", { href: safeUrl(s.discovered_url),
                target: "_blank", rel: "noopener noreferrer", text: "打开" }) : null]));
          });
          tech.appendChild(srcList);
        }
        article.appendChild(tech);

        frag.appendChild(article);
        app.appendChild(frag);
      });
  }

  /* ================= 数据核验（内部工具） ================= */
  function renderPending() {
    return Promise.all([fetchManifest(), fetchJSON("policies/index.json"),
                        fetchJSON("stats/summary.json")]).then(function (data) {
      var idx = data[1], c = data[2].counts;
      var all = idx.policies || [];
      var frag = document.createDocumentFragment();
      frag.appendChild(el("h1", { class: "page-title", text: "数据核验（内部工具）" }));
      frag.appendChild(el("p", { class: "page-sub",
        text: "需人工处理的记录与原因。自动处理与技术状态默认折叠；" +
              "本页与正式收录政策严格分开。" }));

      var BAD = ["attachment_failed", "incomplete", "needs_ocr", "text_truncated"];
      var isBodyBad = function (p) {
        return p.bucket === "body_fail" || BAD.indexOf(p.completeness) >= 0; };
      var groups = [
        { key: "human", title: "需要人工判断", fold: false,
          desc: "LLM分类存疑或要求复核（" + c.review_pending + " 条）。" +
                "处理流程：查看原文 → 判断相关性 → 在审核工具中批准或驳回。",
          match: function (p) { return p.bucket === "review"; } },
        { key: "body", title: "正文或附件失败", fold: false,
          desc: "正文提取失败、截断或附件异常（共 " + c.anomaly_total +
                " 条，其中 " + c.anomaly_in_review + " 条已计入需要人工判断）。",
          match: function (p) { return p.bucket !== "review" &&
            (p.bucket === "body_fail" || p.bucket === "dead") && isBodyBad(p); } },
        { key: "auto", title: "等待自动处理", fold: true,
          desc: "初筛候选等待抓取正文或LLM分类（" + c.classify_pending +
                " 条），无需人工介入。",
          match: function (p) { return p.bucket === "classify" && !isBodyBad(p); } },
        { key: "dead", title: "其他异常", fold: true,
          desc: "死信 " + c.dead_letter + " 条、重复合并 " + c.duplicate_merged + " 条。",
          match: function (p) {
            return (p.bucket === "dead" || p.bucket === "other") && !isBodyBad(p); } }
      ];

      groups.forEach(function (grp) {
        var rows = all.filter(grp.match);
        var wrap = el("section", { class: "check-group" }, [
          el("h2", { class: "section-title",
            text: grp.title + "（" + rows.length + "）" }),
          el("p", { class: "page-sub", text: grp.desc })
        ]);
        if (!rows.length) { wrap.appendChild(emptyBox("暂无数据")); frag.appendChild(wrap); return; }

        var LIMIT = 15, limit = LIMIT;
        var box = el("div", { class: "brief-flow" });
        var moreBtn = null;
        function draw() {
          box.textContent = "";
          rows.slice(0, limit).forEach(function (rec) { box.appendChild(taskRow(rec)); });
          if (moreBtn) moreBtn.style.display = limit < rows.length ? "" : "none";
        }
        if (rows.length > LIMIT) {
          moreBtn = el("button", { class: "btn", type: "button",
            text: "加载更多（还有 " + (rows.length - LIMIT) + " 条）" });
          moreBtn.addEventListener("click", function () {
            limit += LIMIT; draw();
            moreBtn.firstChild.textContent = "加载更多（还有 " +
              Math.max(0, rows.length - limit) + " 条）";
          });
        }
        if (grp.fold) {
          var fold = el("details", { class: "soft-fold" });
          fold.appendChild(el("summary", {
            text: "展开 " + rows.length + " 条“" + grp.title + "”记录" }));
          fold.appendChild(box);
          if (moreBtn) fold.appendChild(moreBtn);
          wrap.appendChild(fold);
        } else {
          wrap.appendChild(box);
          if (moreBtn) wrap.appendChild(moreBtn);
        }
        draw();
        frag.appendChild(wrap);
      });

      app.appendChild(frag);
    });
  }

  function taskRow(rec) {
    var item = el("article", { class: "brief-item task-item" }, [
      el("h3", { class: "brief-title" }, [
        el("a", { href: "#/policy/" + rec.id, text: rec.title })
      ]),
      el("p", { class: "brief-reason pending-text" }, [
        el("strong", { text: "问题：" }),
        t(rec.pending_reason || "正文或元数据不完整，无法完成自动分类。")
      ]),
      el("p", { class: "brief-meta" }, [
        t((rec.region ? rec.region.name : "—") + " · 发现于 " +
          shortDt(rec.first_seen_at) + " · "),
        safeUrl(rec.official_url) ? el("a", {
          href: safeUrl(rec.official_url), target: "_blank",
          rel: "noopener noreferrer", text: "官方原文" }) : t("官方原文缺失")
      ])
    ]);
    return item;
  }

  /* ================= 数据来源与运行状态（内部工具） ================= */
  function renderSources() {
    return Promise.all([fetchManifest(), fetchJSON("stats/coverage.json"),
                        fetchJSON("runs/latest.json")]).then(function (data) {
      var cov = data[1], runs = data[2];
      var frag = document.createDocumentFragment();
      frag.appendChild(el("h1", { class: "page-title",
        text: "数据来源与运行状态（内部工具）" }));
      var ct = cov.totals;
      frag.appendChild(el("p", { class: "page-sub", text: cov.window.note }));
      frag.appendChild(el("div", { class: "grid cols-2" }, [
        el("div", { class: "card" }, [
          el("div", { class: "stat-label", style: "margin-bottom:8px",
                      text: "地区覆盖" }),
          el("div", { class: "badge-row" }, [
            el("span", { class: "badge b-ok",
              text: "已覆盖 " + ct.covered + " / " + ct.regions_local }),
            el("span", { class: "badge b-fail",
              text: "未覆盖 " + ct.uncovered + "（甘肃、合肥）" })
          ])
        ]),
        el("div", { class: "card" }, [
          el("div", { class: "stat-label", style: "margin-bottom:8px",
                      text: "来源验证（配置来源 " + ct.sources_total + "）" }),
          el("div", { class: "badge-row" }, [
            el("span", { class: "badge b-ok", text: "已验证 " + ct.sources_verified }),
            el("span", { class: "badge b-pending", text: "试运行 " + ct.sources_trial }),
            el("span", { class: "badge b-fail", text: "未覆盖 " + ct.sources_failed })
          ])
        ])
      ]));

      frag.appendChild(el("h2", { class: "section-title", text: "最近一次采集" }));
      var runCard = el("div", { class: "card" });
      if (runs.batch) {
        runCard.appendChild(el("p", { style: "margin:0 0 8px" }, [
          el("span", { class: "badge " + batchStatusBadgeClass(runs.batch.status),
                       text: batchStatusLabel(runs.batch.status) }),
          t("　批次 #" + runs.batch.batch_id + " · " +
            shortDt(runs.batch.started_at) + " → " + shortDt(runs.batch.finished_at) +
            "（" + (runs.batch.trigger || "") + "）")
        ]));
        var st = runs.stats || {};
        runCard.appendChild(el("p", { style: "margin:0", text:
          "本批次执行来源 " + st.sources + " / 配置来源 " + ct.sources_total +
          "：发现 " + st.found + " / 新增 " + st.new +
          " / 候选 " + (st.candidates !== undefined ? st.candidates : "—") +
          "；失败 " + st.failed_sources + " · 零结果 " + st.zero_sources }));
        (runs.failures || []).forEach(function (f) {
          runCard.appendChild(el("div", { style: "margin-top:10px" }, [
            el("div", null, [
              t((f.column || f.source_key || "来源") + "：" +
                friendlyError(f.reason || f.anomaly) + "，最近一次采集失败。")
            ]),
            (f.reason || f.anomaly) ? el("details", { class: "tech-details" }, [
              el("summary", { text: "查看技术详情" }),
              el("pre", { text: f.reason || f.anomaly })
            ]) : null
          ]));
        });
      } else runCard.appendChild(emptyBox("暂无数据"));
      frag.appendChild(runCard);

      function sourceTable(srcs) {
        var tb = el("table", { class: "source-table" });
        tb.appendChild(el("tr", null, [
          el("th", { text: "来源栏目" }), el("th", { text: "状态" }),
          el("th", { text: "最近检查" }), el("th", { text: "最近成功" }),
          el("th", { text: "上次采集" }), el("th", { text: "7日/30日稳定性" })
        ]));
        srcs.forEach(function (s) {
          var vb = VERIF_BADGE[s.verification] || VERIF_BADGE.unverified;
          var lastRun = "";
          if (s.last_run) {
            if (s.last_run.reason) lastRun = friendlyError(s.last_run.reason) +
              "（发现 0 / 新增 0）";
            else lastRun = "发现 " + s.last_run.found + " / 新增 " + s.last_run.new +
              (s.last_run.found === 0 ? " · 零结果" : "");
          } else lastRun = "—";
          var nameCell = el("td", null, [
            t(s.column + " "),
            el("span", { class: "badge b-mute", text: s.key }),
            s.type ? el("span", { class: "badge b-mute", text: s.type }) : null
          ]);
          if (s.anomaly_note) {
            nameCell.appendChild(el("div", { class: "tech-details" }, [
              el("summary", { text: "查看技术详情" }),
              el("pre", { text: s.anomaly_note })
            ]));
          }
          tb.appendChild(el("tr", null, [
            nameCell,
            el("td", null, [el("span", { class: "badge " + vb[0], text: vb[1] })]),
            el("td", { text: shortDt(s.last_checked_at) }),
            el("td", { text: shortDt(s.last_success_at) }),
            el("td", { text: lastRun }),
            el("td", null, [
              el("span", { class: "badge " +
                (STABLE_LABEL[s.stable_7d] || STABLE_LABEL.observing)[0],
                text: "7日" + (s.stable_7d === "observing" ? "观察中" :
                  (s.stable_7d === "yes" ? "稳定" : "不稳定")) }), " ",
              el("span", { class: "badge " +
                (STABLE_LABEL[s.stable_30d] || STABLE_LABEL.observing)[0],
                text: "30日" + (s.stable_30d === "observing" ? "观察中" :
                  (s.stable_30d === "yes" ? "稳定" : "不稳定")) })
            ])
          ]));
        });
        return el("div", { class: "table-scroll" }, [tb]);
      }

      if (cov.central) {
        frag.appendChild(el("h2", { class: "section-title",
          text: "中央来源（" + cov.central.sources.length + "）" }));
        frag.appendChild(el("div", { class: "card" }, [sourceTable(cov.central.sources)]));
      }

      frag.appendChild(el("h2", { class: "section-title", text: "监控地区（未覆盖排前）" }));
      var order = { uncovered: 0, trial: 1, covered: 2 };
      var regions = cov.regions.slice().sort(function (a, b) {
        return order[a.status] - order[b.status]; });
      regions.forEach(function (rg) {
        var statusBadge = { covered: ["b-ok", "已覆盖"], trial: ["b-pending", "试运行"],
                            uncovered: ["b-fail", "未覆盖"] }[rg.status];
        var card = el("div", { class: "card region-row" });
        var open = rg.status !== "covered";
        var body = el("div", { style: open ? "" : "display:none",
                               id: "rg-" + rg.region.id });
        var toggle = el("button", { class: "btn link-btn rg-toggle", type: "button",
          "aria-expanded": open ? "true" : "false", "aria-controls": body.id,
          text: open ? "收起 ▴" : "展开 ▾" });
        toggle.addEventListener("click", function () {
          var isOpen = body.style.display !== "none";
          body.style.display = isOpen ? "none" : "";
          toggle.setAttribute("aria-expanded", isOpen ? "false" : "true");
          toggle.textContent = isOpen ? "展开 ▾" : "收起 ▴";
        });
        var head = el("div", { class: "region-head" }, [
          el("span", { class: "rg-name", text: rg.region.name }),
          el("span", { class: "badge " + statusBadge[0], text: statusBadge[1] }),
          el("span", { class: "rg-meta",
            text: rg.sources.length + " 个来源 · 成功 " +
                  rg.sources.filter(function (s) { return s.last_success_at; }).length + " 个" }),
          toggle
        ]);
        card.appendChild(head);
        body.appendChild(sourceTable(rg.sources));
        card.appendChild(body);
        frag.appendChild(card);
      });

      frag.appendChild(el("p", { class: "page-sub", style: "margin-top:18px",
        text: "7日/30日稳定性：连续运行观察不足时如实标注“观察中”，不提前下结论。" }));
      app.appendChild(frag);
    });
  }

  /* ================= 数据说明 ================= */
  function renderAbout() {
    return Promise.all([fetchManifest(), fetchJSON("stats/summary.json")])
      .then(function (data) {
        var mf = data[0], sm = data[1], c = sm.counts;
        var frag = document.createDocumentFragment();
        frag.appendChild(el("h1", { class: "page-title", text: "数据说明" }));
        var article = el("article", { class: "article" });
        article.appendChild(el("h2", { class: "section-title", text: "系统定位" }));
        article.appendChild(el("p", { class: "article-p",
          text: "本站聚合全国人工智能产业政策，由政策采集系统每日从中央与45个监控地区" +
                "的官方来源发现、抓取并经LLM辅助分类后生成静态页面。" }));
        article.appendChild(el("h2", { class: "section-title", text: "相关性分级" }));
        article.appendChild(el("p", { class: "article-p" }, [
          el("span", { class: "badge b-A", text: "A类 · 直接相关" }), t("　"),
          t("直接部署AI技术研发、算力、数据、科技金融或AI应用的正式政策（当前 " +
            c.included_a + " 条）。")
        ]));
        article.appendChild(el("p", { class: "article-p" }, [
          el("span", { class: "badge b-B", text: "B类 · 重要间接相关" }), t("　"),
          t("对AI产业有明显传导作用的政策，如科技金融、数据制度（当前 " +
            c.included_b + " 条）。")
        ]));
        article.appendChild(el("h2", { class: "section-title", text: "阅读提示" }));
        article.appendChild(el("p", { class: "article-p",
          text: "每条政策的“为什么值得关注”与“政策原文证据”均来自LLM分类时引用的" +
                "政策原文；证据缺失时会明确注明，系统不生成替代内容。单条政策可标注" +
                "多个主题，主题数量不可直接相加。发文机关经质量核验后展示，" +
                "未核验通过时显示“发文机关待核验”，原始提取可在详情页“分类与数据详情”中查看。" }));
        article.appendChild(el("h2", { class: "section-title", text: "数据状态" }));
        article.appendChild(el("p", { class: "article-p" }, [
          t("数据日期 " + sm.data_date + " · 待人工核验 " + c.review_pending +
            " 条 · "),
          el("a", { href: "#/pending", text: "进入数据核验" }),
          t("　·　"),
          el("a", { href: "#/sources", text: "查看来源运行状态" })
        ]));
        frag.appendChild(article);
        app.appendChild(frag);
      });
  }

  router();
})();
