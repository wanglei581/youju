"""12/08 正文夹着网页上的字的 9 个网站（_SITE_TEXT_SELECTORS）：只换正文，找发文机关、文号、发布日期
的范围和以前一样。页面按 12/08 抽样看到的结构手写，字是假的。"""

import pytest

from youju.crawler import detail
from youju.crawler.detail import outside_body_lines, parse_detail

BODY = (
    "各有关单位：",
    "现将示例事项通知如下，请于12月20日前报送材料。",
    "示例市某某局",
    "2026年12月4日",
)
_CONTENT = "".join(f"<p>{line}</p>" for line in BODY)
# 广东生态环境厅二维码块的行内样式（和真实页面一样，带浅灰色字）
_GDEE_QR_STYLE = (
    "margin:auto; position:relative; text-align: center; color: #999; font-size: 12px; "
    "line-height: 26px;"
)

PAGES = {
    "gdee.gd.gov.cn": (
        "<div class='content'><div class='hidden-xs nav-gradient'>现在位置：<a>首页</a> &gt; "
        "<a>公告通知</a></div><div class='holder'><div class='headline'><p>示例公告</p></div>"
        "<div><div>2026-12-04 来源： 本网</div><div>【字体：小 中 大】</div><div>分享到：</div>"
        f"</div><div class='article' id='logPanel'>{_CONTENT}<div style='{_GDEE_QR_STYLE}'>"
        "扫一扫在手机打开当前页 <div id='qrcode'></div></div></div></div></div>"
    ),
    "swt.sc.gov.cn": (
        "<div class='news-detail'><h3>示例公告</h3><div class='news-info'><span>来源：办公室</span>"
        "<span>发布时间：2026-12-04</span><span>浏览量：次</span></div>"
        f"<div class='news-d-ct'><ucapcontent>{_CONTENT}</ucapcontent></div>"
        "<div class='zc-other'><h4>相关附件</h4></div>"
        "<div class='news-more'><span>上一篇：</span><span>下一篇：</span></div></div>"
    ),
    "swj.taizhou.gov.cn": (
        "<div class='content'><div class='zhuti'><div class='bt-place'><div class='dqwz'>首页 &gt; "
        "通知公告</div></div><div class='wzzw-box'><div class='wzzw-title'>示例公告</div>"
        "<div class='wzzw-text'>信息来源：市商务局 发布日期：2026-12-04 09:45 浏览次数：</div>"
        f"<div class='wzzw-article'>{_CONTENT}</div><div class='tips'>扫一扫在手机打开当前页</div>"
        "<div class='fenx'>打印此页 关闭窗口</div></div></div></div>"
    ),
    "zshbj.zhoushan.gov.cn": (
        "<div id='barrierfree_container'><div id='pc'><div id='main'><div id='div_main'>"
        "<div id='div_main_nav'>您现在的位置： 网站首页 &gt; 通知公告</div><div id='div_border'>"
        "<div id='div_newsTitle'>示例公告</div><div id='div_newsInfo'>发布日期：2026-12-04 "
        f"字号：[<a>大</a> <a>中</a> <a>小</a>]</div><div id='div_content'>{_CONTENT}</div></div>"
        "</div></div></div><div id='mobile'><div class='m-main'><div class='m-main-body'>"
        f"示例公告{_CONTENT}</div></div></div></div>"
    ),
    "kjj.jiaxing.gov.cn": (
        "<div class='content'><div class='cnt'><table><tr><td>首页 &gt; 公告公示</td></tr></table>"
        "</div><div class='cnt-1'><table><tr><td>示例公告</td></tr><tr><td>发布日期:2026-12-04 "
        "访问次数: 信息来源： 市科技局</td></tr></table><div id='zoom'></div>"
        f"<div style='padding:20px 40px'>{_CONTENT}</div>"
        "<table><tr><td><a href='javascript:window.print()'>打印本页</a></td></tr></table>"
        "</div></div>"
    ),
    "fzggw.jiaxing.gov.cn": (
        "<div class='article'><div class='article-top'><p>示例公告</p></div>"
        "<div class='fbrq-llcs'><span>发布日期：2026-12-04 16:27</span><span>浏览次数：次</span></div>"
        f"<div class='article-conter'>{_CONTENT}</div><div class='dy-gb'><a>打印</a> <a>关闭</a>"
        "</div></div>"
    ),
    "zjamr.zj.gov.cn": (
        "<div class='nr'><div class='nr_yd'><div class='nr_yd_title'>示例公告</div>"
        "<div class='nr_info'><div class='nr_item'>发布日期：2026-12-04</div><div class='nr_item'>"
        f"字体：[大 中 小 ]</div></div><div class='nr_content'>{_CONTENT}</div></div>"
        "<div class='nr_pc'><h1>示例公告</h1><div class='nr_ly'>发布日期：2026-12-04 字体：[大 中 小]"
        f" 浏览次数：</div><div class='nr_text'>{_CONTENT}</div></div></div>"
    ),
    "wap.miit.gov.cn": (
        "<div class='w980 center cmain'><div class='xxgk-box'><div><p>发文机关：示例部办公厅</p>"
        "</div><div><p>发文字号：示例厅函〔2026〕100号</p></div></div><div class='ctitle'>"
        "<h1 id='con_title'>示例通知</h1></div><div class='cinfo center'><span>发布时间：2026-12-04"
        f"</span></div><div class='ccontent center' id='con_con'>{_CONTENT}</div>"
        "<div class='article_fd'>【返回顶部】 【关闭窗口】 【打印本页】</div></div>"
    ),
}
PAGES["www.miit.gov.cn"] = PAGES["wap.miit.gov.cn"]
CHROME = ("首页", "字号", "字体", "浏览", "访问次数", "分享到", "打印", "关闭", "上一篇", "扫一扫")


def _page(host: str) -> str:
    return f"<html><head><title>示例公告</title></head><body>{PAGES[host]}</body></html>"


def _without_site_text(monkeypatch) -> None:
    monkeypatch.setattr(detail, "_SITE_TEXT_SELECTORS", {})
    monkeypatch.setattr(detail, "_SITE_TEXT_JUNK", {})


def test_every_listed_host_has_a_sample() -> None:
    assert set(PAGES) == set(detail._SITE_TEXT_SELECTORS)


@pytest.mark.parametrize("host", sorted(PAGES))
def test_site_text_rule_keeps_only_the_notice(host, monkeypatch) -> None:
    url = f"https://{host}/art/2026/12/4/art_1.html"
    result = parse_detail(_page(host), url)
    # 正文只剩通知本身：标题、发布信息、字号、浏览次数、分享、打印关闭、上一篇下一篇、二维码都不在；
    # 电脑版、手机版两份的网站也只收一份
    assert tuple(result.body_text.splitlines()) == BODY
    assert [word for word in CHROME if word in result.body_text] == []

    # 不用这条规则时（main 的取法）正文带着网页上的字
    _without_site_text(monkeypatch)
    old = parse_detail(_page(host), url)
    assert old.body_text != result.body_text
    assert [word for word in CHROME if word in old.body_text]
    # 发文机关、文号、发布日期、附件和以前一样
    assert (result.issuer, result.doc_number, result.publish_date) == (
        old.issuer,
        old.doc_number,
        old.publish_date,
    )
    assert result.attachments == old.attachments


def test_title_doc_number_is_not_taken_after_narrowing() -> None:
    """正文区收窄以后标题落到正文前面；标题里提到的别的文件的文号不能当成这份文件的文号
    （12/08 抽样：嘉兴发改委"关于对废止……（嘉发改〔2025〕107号）公开征集意见的公告"）。"""
    page = _page("fzggw.jiaxing.gov.cn").replace(
        "<p>示例公告</p>", "<p>关于对废止《示例办法》（示发改〔2025〕107号）公开征集意见的公告</p>"
    )
    result = parse_detail(page, "https://fzggw.jiaxing.gov.cn/art/2026/12/4/art_1.html")
    assert tuple(result.body_text.splitlines()) == BODY
    assert result.doc_number is None


def test_site_text_rule_falls_back_when_element_missing(monkeypatch) -> None:
    """网站改版、页面上没有规则里的元素（或不到 20 字）时照旧走原来的规则。"""
    page = _page("swt.sc.gov.cn").replace("news-d-ct", "news-body-new")
    url = "https://swt.sc.gov.cn/sccom/tzgg/2026/12/4/a.shtml"
    result = parse_detail(page, url)
    _without_site_text(monkeypatch)
    assert parse_detail(page, url) == result


def test_site_text_rule_falls_back_when_box_has_no_body(monkeypatch) -> None:
    """框里取出来的算不上正文（只有一张图片和文件名，不到 30 字）：照旧用原来的正文区，不把正文
    清空（12/08 抽样：浙江市场监管局的遗失声明只有一张图片）。"""
    image_only = "<p><img src='/a.jpg'/>示例公司营业执照遗失声明.jpg</p>"
    page = _page("zjamr.zj.gov.cn").replace(_CONTENT, image_only)
    url = "https://zjamr.zj.gov.cn/art/2026/12/4/art_1.html"
    result = parse_detail(page, url)
    assert "遗失声明" in result.body_text
    lines = outside_body_lines(page, url)
    _without_site_text(monkeypatch)
    assert parse_detail(page, url) == result
    assert outside_body_lines(page, url) == lines


def test_styled_qr_block_is_not_proof_for_refetch() -> None:
    """gdee 的二维码块带行内样式：取正文时照样跳过，但 refetch-bodies 核对时不拿它作证（行内样式
    只认普通排版，见 outside_body_lines），所以这类网站预览里归"其他变化"，看过再加 --include-changed。"""
    page = _page("gdee.gd.gov.cn")
    url = "https://gdee.gd.gov.cn/ggtz3126/content/post_1.html"
    assert "扫一扫" not in parse_detail(page, url).body_text
    lines = outside_body_lines(page, url)
    assert lines is not None
    assert "扫一扫在手机打开当前页" not in lines


def test_site_text_rule_only_for_its_host() -> None:
    """规则只对写明的网站（主机名精确匹配）用。"""
    page = _page("swj.taizhou.gov.cn")
    other = parse_detail(page, "https://swj.example.gov.cn/art/1.html")
    assert "浏览次数" in other.body_text


def test_removed_lines_are_page_words_for_refetch() -> None:
    """youju refetch-bodies 核对去掉的行时，按同一个正文区找正文外面的字：二维码块（_SITE_TEXT_JUNK）
    也算正文外面的（这里去掉了它的行内样式，带样式的见下一个测试）。"""
    lines = outside_body_lines(_page("swt.sc.gov.cn"), "https://swt.sc.gov.cn/a.shtml")
    assert lines is not None
    assert "示例公告" in lines and "上一篇：下一篇：" in lines
    assert not set(BODY) & set(lines)
    page = _page("gdee.gd.gov.cn").replace(f" style='{_GDEE_QR_STYLE}'", "")
    lines = outside_body_lines(page, "https://gdee.gd.gov.cn/ggtz3126/content/post_1.html")
    assert lines is not None
    assert "扫一扫在手机打开当前页" in lines
    assert not set(BODY) & set(lines)
