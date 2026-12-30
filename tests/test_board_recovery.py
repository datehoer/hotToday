"""Offline checks for the publishers' public ranking and discussion lists."""
from datetime import datetime
from unittest import TestCase
from unittest.mock import patch

from sources.dcinside import spider as dc
from sources.geekzone import spider as gz
from sources.kuandaishan import spider as kds


class RealtimeBestTests(TestCase):
    def test_matches_the_two_sections_without_featured_cards_or_recommendations(self):
        def row(number, board="dcbest"):
            return f"""<a class="row main_log" section_code="realtime_best_p"
                href="https://gall.dcinside.com/board/view/?id={board}&amp;no={number}">
                <span class="tit"><span>Topic {number}</span><em class="cmt">[41]</em></span>
                <span class="m-stat"><em class="sr">추천 </em>30</span>
                <span class="m-stat"><svg></svg><em class="sr">조회 </em>3,723</span></a>"""

        page = f"""<section id="rtb10"><a class="main_log" href="/board/view/?id=dcbest&amp;no=1">
           Featured</a>{row(90, "other")}{row(92)}</section>
           {row(91)}<section id="rtb10-more">{row(92)}{row(89)}</section>"""
        rows = dc.parse_page(page)
        self.assertEqual([r["title"] for r in rows], ["Topic 92", "Topic 89"])
        self.assertEqual(rows[0]["url"], "https://gall.dcinside.com/board/view/?id=dcbest&no=92")
        self.assertEqual(rows[0]["hotScore"], 3723)
        with self.assertRaisesRegex(ValueError, "missing view count"):
            dc.parse_page(page.replace("조회", "추천"))


class RecentForumsTests(TestCase):
    def test_uses_the_official_forums_feed_and_keeps_latest_post_order(self):
        def item(number, host="www.geekzone.co.nz"):
            return f"""<item><title> NZ &amp; IT {number} </title>
                <link>https://{host}/forums.asp?forumid=10&amp;topicid={number}</link></item>"""

        feed = ("<rss><channel>" + item(37, "other.example") + item(31) + item(31) +
                "".join(item(i) for i in range(20)) + "</channel></rss>")
        with patch.object(gz, "urlopen") as get:
            get.return_value.__enter__.return_value.read.return_value = feed.encode()
            rows = gz.get_data()
            self.assertEqual(get.call_args.args[0].full_url,
                             "https://gadget.geekzone.co.nz/geekzone_forums_rss_all.asp")
        self.assertEqual(len(rows), 20)
        self.assertEqual(rows[0], {"title": "NZ & IT 31", "hotScore": 0,
                                   "url": "https://www.geekzone.co.nz/forums.asp?forumid=10&topicid=31"})
        self.assertEqual(rows[-1]["title"], "NZ & IT 18")

    def test_does_not_substitute_a_news_feed_for_forum_discussions(self):
        with self.assertRaises(ValueError):
            gz.parse_feed("""<rss><channel><item><title>Review</title>
                <link>https://www.geekzone.co.nz/content.asp?contentid=1</link></item></channel></rss>""")


def thread(tid, date, replies, pin="", href=None):
    link = href or f"/new/thread/detail?tid={tid}"
    return f"""<div class="list-item" id="topic-{tid}">{pin}
        <div class="subject"><a href="{link}"><span>Topic {tid}</span></a></div>
        <div class="content-middle-left"><div>poster</div><div>{date}</div></div>
        <div class="bottom-left-item"><img alt="msgNum"/><span>{replies}</span></div></div>"""


class KdsTests(TestCase):
    now = datetime(2026, 1, 1, 9, 30, tzinfo=kds.SHANGHAI)

    def test_prefers_native_chart_and_only_preserves_thread_links(self):
        with patch.object(kds.requests, "post") as get, patch.object(kds, "_render_home") as render:
            get.return_value.json.return_value = {
                "day": "", "week": '<li><a href="/t_12345.html">Daily</a><a href="/">Home</a></li>',
                "month": '<a href="/t_23456.html">Monthly</a>'}
            rows = kds.get_kuandaishan_data()["data"]
            render.assert_not_called()
        self.assertEqual(rows, [{"title": "Daily", "url": kds.HOME.replace("/home", "/thread/detail?tid=12345"),
                                "hotScore": 0, "ranking": "week"}])

    def test_empty_charts_use_only_recent_active_posts_in_reply_order(self):
        text = "".join((
            thread(1, "12-31 09:30", 5), thread(2, "12-31 09:29", 500),
            thread(3, "01-01 09:31", 300), thread(4, "2025-12-31 23:00", "1,125"),
            thread(5, "01-01 08:00", 800, '<div class="pin">广告</div>'),
            thread(6, "01-01 08:00", 600, href="https://other.example/new/thread/detail?tid=6"),
            thread(7, "01-01 09:20", 5), thread(1, "12-31 09:30", 5),
            thread(8, "01-01 08:00", 100, href="/new/thread/detail?tid=11"),
            thread(9, "02-30 09:00", 10), thread(10, "01-01 08:00", "-"),
        ))
        with patch.object(kds.requests, "post") as post, patch.object(kds, "_render_home", return_value=text), \
                patch.object(kds, "datetime", wraps=datetime) as clock:
            clock.now.return_value = self.now
            post.return_value.json.return_value = {"day": "", "week": "", "month": "", "soft": "advert"}
            rows = kds.get_kuandaishan_data()["data"]
        self.assertEqual([row["title"] for row in rows], ["Topic 4", "Topic 1", "Topic 7"])
        self.assertEqual([row["hotScore"] for row in rows], [1125, 5, 5])
        self.assertEqual({row["ranking"] for row in rows}, {"active_replies_24h"})

    def test_invalid_pages_never_report_success(self):
        with self.assertRaises(ValueError):
            kds.parse_active("<p>Sign in</p>", self.now)
        with self.assertRaises(ValueError):
            kds.parse_hot({"error": "not available"})
