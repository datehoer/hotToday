"""Short, complete publisher bulletins must not weaken generic full-text checks."""

import unittest

from collector.press.detail import extract


def yonhap(title, lines):
    markup = f'<title>{title} | Yonhap News Agency</title><article class="story-news">'
    markup += "".join(f"<p>{line}</p>" for line in lines) + "</article>"
    return extract("yna", markup, "https://en.yna.co.kr/view/AEN20261230000000320")


class BulletinTests(unittest.TestCase):
    def test_attributed_appointment_requires_body_not_intro(self):
        title = "张三任示例市委委员、常委"
        sentence = "据示例日报，有关部门批准，张三同志任示例市委委员、常委。"
        page = (f'<div class="title"><h1>{title}</h1><em class="f-fl">2026-12-22 11:20:00</em></div>'
                f'<div class="intro">{sentence}</div><div id="multi-text">{{}}</div>')

        def parse(body):
            return extract("diyicaijing", page.format(body), "https://www.yicai.com/news/101.html")

        item = parse(f'<p>{sentence}</p><p class="ad">广告</p>')
        self.assertEqual(item["article_kind"], "article")
        self.assertEqual(item["content"], sentence)
        for fragment in ("", f"<p>{title}。</p>", f"<p hidden>{sentence}</p>",
                         f'<p class="ad">{sentence}</p>', f"<p>{sentence[:-1]}…</p>",
                         f"<p>{sentence[:-1]}，请点击查看原文。</p>",
                         f"<p>{sentence.replace('张三', '李四')}</p>"):
            with self.subTest(body=fragment):
                self.assertEqual(parse(fragment)["lead_reason"], "missing_text")
        self.assertEqual(parse(f'<p class="paywall">{sentence}</p>')["lead_reason"], "restricted")

    def test_koribor_requires_all_terms_and_end_marker(self):
        title = "The Korea Interbank Offered Rates (KORIBOR)"
        lines = ["SEOUL, Dec. 22 (Yonhap) -- Latest KORIBOR figures.", "Term Today (%) Previous Session (%)"]
        lines += [term + " 2.20 2.19" for term in ("1-W", "1-M", "2-M", "3-M", "6-M", "12-M")]
        self.assertEqual(yonhap(title, lines + ["(END)"])["content"], "\n\n".join(lines))
        for partial in (lines, lines[:-1] + ["(END)"], lines[:-1] + [lines[-2], "(END)"]):
            self.assertEqual(yonhap(title, partial)["lead_reason"], "missing_text")
        self.assertEqual(yonhap("Unrelated", lines + ["(END)"])["article_kind"], "lead")

    def test_price_sheet_preserves_individual_quotes(self):
        title = "KOSPI 200 Closing Price List-2"
        quotes = [f"Stock{i} 1,234 UP 20" for i in range(40)]
        table = "<br>".join(quotes + ["(MORE)"])
        self.assertEqual(yonhap(title, [table])["content"].split("\n\n"), quotes)
        self.assertEqual(yonhap(title, [table.replace("(MORE)", "")])["article_kind"], "lead")
        self.assertEqual(yonhap(title, [table.replace("Stock1 ", "")])["article_kind"], "lead")
        self.assertEqual(yonhap(title, ["<br>".join(quotes[1:] + ["(MORE)"])])["article_kind"], "lead")

    def test_weather_table_requires_all_cities(self):
        title = "Tuesday's weather forecast"
        lines = ["SEOUL, Dec. 22 (Yonhap) -- Weather<br>forecast for 12 major cities.",
                 "Temperature (C) Condition Possibility", "High/Low of Rain (%)"]
        lines += [f"City{i} 06/-2 Sunny 0" for i in range(12)]
        result = yonhap(title, lines + ["(END)"])
        self.assertEqual(result["content"], "\n\n".join(lines).replace("<br>", " "))
        self.assertEqual(yonhap(title, lines[:-1] + ["(END)"])["article_kind"], "lead")

    def test_market_headline_without_body_stays_a_lead(self):
        item = yonhap("KOSPI 2,000.55 DN 4.42 points (open)", ["(END)"])
        self.assertEqual(item["lead_reason"], "breaking_news")
        self.assertNotIn("content", item)
        self.assertEqual(yonhap("Regular report", ["(END)"])["lead_reason"], "missing_text")
