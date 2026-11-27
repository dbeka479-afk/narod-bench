import json
import socket

from django.core.cache import cache
from django.test import TestCase

from .engine import analysis, cpus, meta
from .management.commands.serve import DualStackServer
from .models import Result
from .payload import clean


def fake(name="Друг", cpu_key="amd-ryzen-7-6800h", cpu="AMD Ryzen 7 6800H", k=1.0, device=None, threads=16,
         drop_to=9, freq=4.5):
    """Результат в том виде, в каком его присылает браузер."""
    return dict(
        format=meta.FORMAT, uid=f"uid-{name}-{k}-{cpu_key}", device=device or f"dev-{name}", name=name, duration=62,
        system=dict(cpu_key=cpu_key, cpu=cpu, threads=threads, cores=threads // 2, browser="Edge 142", engine="V8",
                    os="Windows", gpu="ANGLE (AMD, AMD Radeon(TM) Graphics (0x00001681) Direct3D11)",
                    power=dict(battery=True, plugged=True, percent=90)),
        single={t: dict(rate=meta.REF[t] * k, check=1) for t in meta.KEYS},
        multi={t: dict(rate=meta.REF[t] * 8 * k, check=1) for t in meta.KEYS},
        scaling=[dict(k=n, rate=10.0 * (min(n, 8) + max(0, n - 8) * 0.0625),
                      speedup=float(min(n, 8) + max(0, n - 8) * 0.0625)) for n in (1, 2, 4, 8, 16)],
        marathon=dict(series=[10, 10, 10, drop_to, drop_to, drop_to]),
        freq=dict(single=freq, multi=3.9, hot=3.7), fps=dict(fps=150 * k),
    )


class CatalogTests(TestCase):
    def test_catalog_is_consistent(self):
        self.assertGreater(len(cpus.CATALOG), 300)
        for c in cpus.CATALOG.values():
            self.assertIn(c["vendor"], cpus.VENDORS, c["name"])
            self.assertGreaterEqual(c["threads"], c["cores"], c["name"])
            if c["base"] and c["boost"]:
                self.assertLessEqual(c["base"], c["boost"], c["name"])
            # у телефонного чипа должна быть графика (по ней он угадывается), у компьютерного — нет поля графики телефона
            self.assertEqual(bool(c["gpu"]), c["seg"] == "p", c["name"])

    def test_phones_are_in_catalog(self):
        """Телефонные чипы: Snapdragon, MediaTek, Exynos, Tensor, Apple A — отдельный вид «телефон / планшет»."""
        for key in ("qualcomm-snapdragon-8-gen-3", "qualcomm-snapdragon-8-plus-gen-1", "qualcomm-snapdragon-680",
                    "mediatek-helio-g99", "mediatek-dimensity-6100-plus", "samsung-exynos-1380", "google-tensor-g2",
                    "apple-a15-bionic", "unisoc-t606"):
            self.assertEqual(cpus.get(key)["seg"], "p", key)
        self.assertEqual(cpus.get("qualcomm-snapdragon-8-gen-1")["name"], "Qualcomm Snapdragon 8 Gen 1")
        self.assertEqual(cpus.get("qualcomm-snapdragon-8-plus-gen-1")["name"], "Qualcomm Snapdragon 8+ Gen 1")

    def test_match_free_text(self):
        self.assertEqual(cpus.match("AMD Ryzen 7 6800H with Radeon Graphics")["key"], "amd-ryzen-7-6800h")
        self.assertEqual(cpus.match("i7-12700K")["key"], "intel-core-i7-12700k")
        self.assertEqual(cpus.match("Intel(R) Core(TM) i7-12700 CPU")["key"], "intel-core-i7-12700")
        self.assertEqual(cpus.match("Ryzen 5 5600X")["key"], "amd-ryzen-5-5600x")
        self.assertEqual(cpus.match("Apple M2 Pro")["key"], "apple-m2-pro")
        self.assertEqual(cpus.match("Snapdragon 8 Gen 3")["key"], "qualcomm-snapdragon-8-gen-3")
        self.assertEqual(cpus.match("snapdragon 8+ gen 1")["key"], "qualcomm-snapdragon-8-plus-gen-1")
        self.assertEqual(cpus.match("Helio G99")["key"], "mediatek-helio-g99")
        self.assertEqual(cpus.match("Dimensity 6100+")["key"], "mediatek-dimensity-6100-plus")
        self.assertEqual(cpus.match("Exynos 1380")["key"], "samsung-exynos-1380")
        self.assertEqual(cpus.match("i5-12600KF")["key"], "intel-core-i5-12600kf")
        self.assertIsNone(cpus.match("Эльбрус-8СВ"))

    def test_gpu_rules_are_valid_and_used(self):
        """Правила графики — регулярные выражения, понятные и Python, и JavaScript (без (?<…) и (?P…)),
        и каждое семейство встречается хотя бы у одного процессора справочника."""
        import re
        fams = {f for c in cpus.CATALOG.values() for f in c["fam"]}
        for pattern, fs in cpus.GPU_RULES:
            re.compile(pattern, re.I)
            self.assertNotIn("(?<", pattern)
            self.assertNotIn("(?P", pattern)
            for f in fs.split():
                self.assertIn(f, fams, pattern)

    def test_gpu_rules_by_device_id(self):
        import re

        def fam(renderer):  # как в браузере: первое подходящее правило
            return next((fs for pattern, fs in cpus.GPU_RULES if re.search(pattern, renderer, re.I)), None)
        self.assertEqual(fam("ANGLE (Intel, Intel(R) HD Graphics 4600 (0x00000412) Direct3D11)"), "hsw-s")
        self.assertEqual(fam("ANGLE (Intel, Intel(R) HD Graphics 630 (0x00005912) Direct3D11)"), "kbl-s")
        self.assertEqual(fam("ANGLE (Intel, Intel(R) HD Graphics 620 (0x00005916) Direct3D11)"), "kbl-u")
        self.assertEqual(fam("ANGLE (Intel, Intel(R) UHD Graphics 620 (0x00005917) Direct3D11)"), "kbl-r")
        self.assertEqual(fam("Intel(R) HD Graphics 530"), "skl-s skl-h")
        self.assertEqual(fam("Intel(R) UHD Graphics 630"), "cfl-s cfl-h cml-s cml-h")  # не путается со старой HD 630
        self.assertEqual(fam("ANGLE (Qualcomm, Qualcomm(R) Adreno(TM) X1-85 GPU Direct3D11)"), "x1")

    def test_new_mediatek_chips(self):
        """Новые MediaTek 2023–2025: без них телефон с Mali-G720 (Dimensity 8400) получал пустой список."""
        for key, gpu in (("mediatek-dimensity-9500", "Mali-G1-Ultra MC12"), ("mediatek-dimensity-9400-plus", "Immortalis-G925 MC12"),
                         ("mediatek-dimensity-8450", "Mali-G720 MC7"), ("mediatek-dimensity-8400", "Mali-G720 MC7"),
                         ("mediatek-dimensity-8350", "Mali-G615 MC6"), ("mediatek-dimensity-7400", "Mali-G615 MC2"),
                         ("mediatek-dimensity-7020", "PowerVR BXM-8-256"), ("mediatek-dimensity-6400", "Mali-G57 MC2"),
                         ("mediatek-helio-g200", "Mali-G57 MC2"), ("mediatek-helio-g100", "Mali-G57 MC2"),
                         ("mediatek-helio-g91", "Mali-G52 MC2")):
            c = cpus.get(key)
            self.assertIsNotNone(c, key)
            self.assertEqual((c["seg"], c["vendor"], c["gpu"]), ("p", "mediatek", gpu), key)
        self.assertEqual(cpus.match("Dimensity 8400 Ultra")["key"], "mediatek-dimensity-8400")

    def test_model_rules_point_to_catalog(self):
        import re
        for pattern, keys in cpus.MODEL_RULES:
            re.compile(pattern, re.I)
            self.assertNotIn("(?<", pattern)
            for k in keys.split():
                self.assertEqual(cpus.get(k)["seg"], "p", (pattern, k))
        for k in cpus.POPULAR:
            self.assertIsNotNone(cpus.get(k), k)


class PayloadTests(TestCase):
    def test_scores_are_recomputed_on_server(self):
        p = fake(k=1.5)
        p["scores"] = dict(single=999999, multi=999999)  # браузер не может подсунуть свои очки
        c = clean(p)
        self.assertAlmostEqual(c["scores"]["single"], 1500, delta=0.5)
        self.assertAlmostEqual(c["scores"]["multi"], 12000, delta=1)
        self.assertEqual(c["multi"]["int"]["speedup"], 8.0)
        self.assertAlmostEqual(c["marathon"]["drop"], 10.0, places=1)
        self.assertEqual(c["freq"]["single"], 4.5)
        self.assertEqual(c["fps"]["fps"], 225.0)

    def test_cpu_name_comes_from_catalog(self):
        p = fake()
        p["system"]["cpu"] = "что угодно"
        c = clean(p)
        self.assertEqual(c["system"]["cpu"], "AMD Ryzen 7 6800H")
        self.assertEqual(c["system"]["vendor"], "amd")

    def test_unknown_cpu_is_kept_as_typed(self):
        c = clean(fake(cpu_key="", cpu="Эльбрус-8СВ"))
        self.assertEqual((c["system"]["cpu_key"], c["system"]["cpu"], c["system"]["vendor"]), ("", "Эльбрус-8СВ", "other"))
        c = clean(fake(cpu_key="", cpu="Dimensity 9600"))  # нет в справочнике, но фирма понятна
        self.assertEqual((c["system"]["cpu_key"], c["system"]["vendor"]), ("", "mediatek"))
        c = clean(fake(cpu_key="", cpu="ryzen 5 5600x"))  # вписанный от руки, но есть в справочнике
        self.assertEqual(c["system"]["cpu_key"], "amd-ryzen-5-5600x")

    def test_phone_result(self):
        c = clean(fake(cpu_key="qualcomm-snapdragon-680", cpu="", threads=8))
        self.assertEqual((c["system"]["cpu"], c["system"]["vendor"]), ("Qualcomm Snapdragon 680", "qualcomm"))

    def test_rejects_garbage(self):
        for bad in ({}, {"format": "narod-bench/2"}, dict(fake(), single={})):
            with self.assertRaises(ValueError):
                clean(bad)
        p = fake()
        p["single"]["int"]["rate"] = float("nan")
        with self.assertRaises(ValueError):
            clean(p)

    def test_rejects_impossible_results(self):
        with self.assertRaises(ValueError):
            clean(fake(k=50))  # один поток в 50 раз быстрее эталона
        p = fake()
        p["multi"]["int"]["rate"] = meta.REF["int"] * 100  # ускорение ×100 на 16 потоках
        with self.assertRaises(ValueError):
            clean(p)

    def test_bad_optional_numbers_become_empty(self):
        p = fake()
        p["freq"] = dict(single=99, multi="x", hot=None)
        p["fps"] = dict(fps=-5)
        c = clean(p)
        self.assertEqual(c["freq"], dict(single=None, multi=None, hot=None))
        self.assertIsNone(c["fps"]["fps"])

    def test_ram_and_windows_version(self):
        p = fake()
        p["system"].update(ram=8, os="Windows 11")
        c = clean(p)
        self.assertEqual(c["system"]["ram"], 8)
        self.assertEqual(c["system"]["os"], "Windows 11")
        for bad in ("много", -1, None):
            p["system"]["ram"] = bad
            self.assertIsNone(clean(p)["system"]["ram"])


class AnalysisTests(TestCase):
    def save(self, **kw):
        d = clean(fake(**kw))
        s = d["system"]
        return Result.objects.create(
            uid=d["uid"], device=d["device"], name=d["name"], cpu_key=s["cpu_key"], cpu=s["cpu"], vendor=s["vendor"],
            threads=s["threads"], engine=s["engine"], single=d["scores"]["single"], multi=d["scores"]["multi"],
            fps=d["fps"]["fps"], freq=d["freq"]["single"], freq_all=d["freq"]["multi"], drop=d["marathon"]["drop"], data=d)

    def test_first_of_its_kind(self):
        r = self.save()
        a = analysis.build(r)
        self.assertEqual(a["rank"], 1)
        self.assertIsNone(a["pct"]["multi"])
        self.assertEqual(a["health"]["checks"][0]["title"], "Сравнить пока не с кем")
        self.assertEqual(a["eff"], round(r.multi / 45, 1))

    def test_weaker_than_same_model_and_hot(self):
        self.save(name="A", k=1.0)
        self.save(name="B", k=1.05)
        r = self.save(name="C", k=0.6, drop_to=7, freq=2.4)
        h = analysis.build(r)["health"]
        self.assertEqual(h["level"], "bad")
        titles = [c["title"] for c in h["checks"]]
        self.assertIn("Заметно слабее таких же процессоров", titles)
        self.assertIn("Частота сильно ниже паспортной", titles)
        self.assertIn("Сильный нагрев", titles)

    def test_healthy(self):
        self.save(name="A", k=1.0)
        r = self.save(name="B", k=1.02, drop_to=9.8, freq=4.5)
        h = analysis.build(r)["health"]
        self.assertEqual(h["level"], "ok")
        self.assertEqual(h["title"], "Процессор не ослаб — работает как положено")

    def test_leaderboard_groups_by_cpu(self):
        self.save(name="A", k=1.0)
        self.save(name="B", k=1.2)
        self.save(name="C", cpu_key="intel-core-i7-11800h", cpu="Intel Core i7-11800H", k=0.9)
        board = analysis.leaderboard("multi", "cpu")
        self.assertEqual([g["cpu"] for g in board], ["AMD Ryzen 7 6800H", "Intel Core i7-11800H"])
        self.assertEqual(board[0]["count"], 2)
        self.assertAlmostEqual(board[0]["multi"], 9600, delta=1)
        self.assertEqual(len(analysis.leaderboard("fps", "runs")), 3)

    # ------- понятное сравнение для обычного человека

    SD8 = dict(cpu_key="qualcomm-snapdragon-8-gen-3", cpu="Qualcomm Snapdragon 8 Gen 3", threads=8)
    I5 = dict(cpu_key="intel-core-i5-8250u", cpu="Intel Core i5-8250U", threads=8)

    def test_no_minus_zero(self):
        """Нагрев 0 % показывается как «+0,0», а не «−0,0»."""
        from .templatetags.bench_extras import neg, signed
        self.assertEqual(signed(neg(0.0)), "+0,0")
        self.assertEqual(signed(neg(4.2)), "−4,2")
        self.assertIsNone(neg(None))

    def test_times_words(self):
        self.assertEqual(analysis.times(1.5), "в 1,5 раза")
        self.assertEqual(analysis.times(2.04), "в 2 раза")
        self.assertEqual(analysis.times(5.0), "в 5 раз")
        self.assertEqual(analysis.times(12.2), "в 12 раз")
        self.assertEqual(analysis.times(22), "в 22 раза")

    def test_compare_alone(self):
        c = analysis.compare(5000, 700, "pc")
        self.assertEqual(c["total"], 0)
        self.assertIsNone(c["percentile"])
        self.assertEqual(c["title"], "Вы первый на сайте")
        self.assertEqual([x["me"] for x in c["ladder"]], [True])

    def test_compare_too_few_cpus_no_verdict(self):
        """С одним-двумя процессорами на сайте не пишем «Высокая производительность» и «быстрее 100%»."""
        self.save(name="A", k=1.0)
        c = analysis.compare(5000, 700, "pc")
        self.assertIsNone(c["percentile"])
        self.assertEqual(c["title"], "Ваш результат")
        self.assertIn("мало", c["line"])
        self.assertEqual([x["name"] for x in c["ladder"]], ["Ryzen 7 6800H", "Вы"])

    def test_compare_counts_cpus_not_runs(self):
        for i, k in enumerate((1.0, 1.1, 1.2)):  # три замера одного процессора — это один процессор, медиана 8800
            self.save(name=f"A{i}", k=k)
        self.save(name="B", k=0.4, **self.I5)    # 3200
        self.save(name="C", k=0.5, **self.SD8)   # 4000
        c = analysis.compare(6000, 900, "pc")
        self.assertEqual((c["beaten"], c["total"], c["percentile"]), (2, 3, 67))
        self.assertEqual(c["line"], "Быстрее 2 из 3 процессоров на сайте")
        self.assertEqual(c["title"], "Выше среднего")
        self.assertEqual([x["name"] for x in c["ladder"]], ["Ryzen 7 6800H", "Вы", "Snapdragon 8 Gen 3", "Core i5-8250U"])
        self.assertEqual([x["kind"] for x in c["ladder"]], ["ноутбук", "", "телефон", "ноутбук"])
        self.assertEqual(c["ladder"][0]["w"], 100)
        self.assertEqual(c["phrases"], ["В 1,5 раза быстрее, чем телефон на Snapdragon 8 Gen 3",
                                        "В 1,5 раза медленнее, чем ноутбук на Ryzen 7 6800H"])

    def test_compare_same_cpu_and_unknown_names(self):
        """Свой же процессор у других помечен, но с ним не сравниваем словами; вписанные от руки имена не в лесенке."""
        self.save(name="A", k=1.0)
        self.save(name="X", cpu_key="", cpu="asd", k=0.7)
        self.save(name="C", k=0.5, **self.SD8)
        c = analysis.compare(8100, 980, "pc", cpu_key="amd-ryzen-7-6800h")
        self.assertEqual(c["total"], 3)
        names = [x["name"] for x in c["ladder"]]
        self.assertNotIn("asd", names)
        self.assertEqual(names[0], "Вы · Ryzen 7 6800H")
        same = next(x for x in c["ladder"] if x["name"] == "Ryzen 7 6800H")
        self.assertTrue(same["same"])
        self.assertEqual(c["phrases"], ["В 2 раза быстрее, чем телефон на Snapdragon 8 Gen 3"])

    def test_ladder_fills_from_one_side(self):
        """Если вы первый или последний, лесенка всё равно показывает до 7 строк, а не 4."""
        phones = [c for c in cpus.CATALOG.values() if c["seg"] == "p"][:8]
        for i, c in enumerate(phones):
            self.save(name=f"P{i}", cpu_key=c["key"], cpu=c["name"], threads=8, k=0.1 * (i + 1))
        top = analysis.compare(99999, 2000, "phone")["ladder"]
        self.assertEqual(len(top), 7)
        self.assertTrue(top[0]["me"])
        bottom = analysis.compare(1, 1, "phone")["ladder"]
        self.assertEqual(len(bottom), 7)
        self.assertTrue(bottom[-1]["me"])

    def test_compare_close_is_about_the_same(self):
        self.save(name="C", k=0.5, **self.SD8)
        self.assertEqual(analysis.compare(4200, 600, "phone")["phrases"][0], "Примерно как телефон на Snapdragon 8 Gen 3")

    def test_compare_excludes_this_result(self):
        r = self.save(name="A", k=1.0)
        c = analysis.compare(r.multi, r.single, "pc", cpu_key=r.cpu_key, exclude_id=r.id)
        self.assertEqual(c["total"], 0)

    def test_fit_for_pc_and_phone(self):
        strong = {t["title"]: t["level"] for t in analysis.fit(8200, 1035, "pc")}
        self.assertEqual(strong["Современные игры"], "ok")
        self.assertEqual(strong["Стримы и 3D"], "ok")
        old = {t["title"]: t["level"] for t in analysis.fit(1500, 550, "pc")}
        self.assertEqual(old["Браузер, учёба, фильмы"], "ok")
        self.assertEqual(old["Современные игры"], "no")
        ultrabook = {t["title"]: t["level"] for t in analysis.fit(3000, 650, "pc")}
        self.assertEqual(ultrabook["Современные игры"], "slow")
        phone = {t["title"]: t["level"] for t in analysis.fit(1487, 466, "phone")}
        self.assertEqual(phone["Соцсети, браузер, видео"], "ok")
        self.assertEqual(phone["Тяжёлые игры"], "slow")
        self.assertNotIn("Стримы и 3D", phone)


class PageTests(TestCase):
    def setUp(self):
        cache.clear()

    def save(self, p, ip="10.0.0.1"):
        return self.client.post("/api/save/", json.dumps(p), content_type="application/json", REMOTE_ADDR=ip)

    def test_flow(self):
        self.assertContains(self.client.get("/top/"), "Здесь пока пусто")
        r1 = self.save(fake("Шакс", k=1.1))
        self.assertEqual(r1.status_code, 200, r1.content)
        r2 = self.save(fake("Друг", cpu_key="intel-core-i7-11800h", cpu="Intel Core i7-11800H"))
        page = self.client.get(r2.json()["url"])
        self.assertContains(page, "Intel Core i7-11800H")
        self.assertContains(page, "Не ослаб ли процессор?")
        self.assertContains(page, "45 Вт")
        top = self.client.get("/top/")
        self.assertContains(top, "Ryzen 7 6800H")
        self.assertContains(top, "i7-11800H")
        for url in ["/", "/top/?view=runs&sort=fps", "/top/?sort=eff", "/top/?sort=bogus", r1.json()["url"]]:
            self.assertEqual(self.client.get(url).status_code, 200, url)

    def test_unknown_cpu_result_page(self):
        r = self.save(fake("X", cpu_key="", cpu="Эльбрус-8СВ", threads=8))
        page = self.client.get(r.json()["url"])
        self.assertContains(page, "нет в справочнике")

    def test_phone_result_page_and_top(self):
        r = self.save(fake("Тел", cpu_key="mediatek-helio-g99", cpu="MediaTek Helio G99", threads=8))
        page = self.client.get(r.json()["url"])
        self.assertContains(page, "MediaTek Helio G99")
        self.assertContains(page, "телефон / планшет")
        top = self.client.get("/top/")
        self.assertContains(top, 'data-vendor="mediatek">MediaTek</span> Helio G99')

    def test_save_bad_request(self):
        r = self.client.post("/api/save/", "не json", content_type="application/json")
        self.assertEqual(r.status_code, 400)
        self.assertIn("error", r.json())

    def test_save_is_idempotent(self):
        self.save(fake())
        self.save(fake())
        self.assertEqual(Result.objects.count(), 1)

    def test_rate_limit(self):
        from .views import SAVE_LIMIT
        for i in range(SAVE_LIMIT):
            self.assertEqual(self.save(fake(f"n{i}")).status_code, 200)
        self.assertEqual(self.save(fake("лишний")).status_code, 429)
        self.assertEqual(self.save(fake("другой адрес"), ip="10.0.0.2").status_code, 200)

    def test_no_public_delete(self):
        r = self.save(fake())
        self.assertEqual(self.client.post(f"/r/{r.json()['id']}/delete/").status_code, 404)

    def test_home_has_config(self):
        page = self.client.get("/")
        self.assertContains(page, '"format": "narod-bench/3"')
        self.assertContains(page, "amd-ryzen-7-6800h")

    OTHERS = (("B", 0.3, "qualcomm-snapdragon-8-gen-3", "Qualcomm Snapdragon 8 Gen 3"),
              ("C", 0.2, "intel-core-i5-8250u", "Intel Core i5-8250U"),
              ("D", 0.1, "mediatek-helio-g99", "MediaTek Helio G99"))

    def save_others(self):
        for name, k, key, cpu in self.OTHERS:
            self.assertEqual(self.save(fake(name, k=k, cpu_key=key, cpu=cpu, threads=8)).status_code, 200)

    def test_comparison_before_save(self):
        """Сравнение до сохранения: ничего не записывает, отдаёт готовый блок для страницы теста."""
        d = self.client.get("/api/comparison/", {"multi": 7480, "single": 900, "kind": "pc"}).json()
        self.assertIsNone(d["percentile"])
        self.assertIn("Вы первый на сайте", d["html"])
        self.save_others()
        d = self.client.get("/api/comparison/", {"multi": 4000, "single": 500, "kind": "pc",
                                                  "cpu": "amd-ryzen-7-6800h"}).json()
        self.assertEqual(Result.objects.count(), 3)
        self.assertEqual(d["percentile"], 100)
        for text in ("Быстрее всех 3 процессоров на сайте", "Вы среди других устройств", "Вы · Ryzen 7 6800H",
                     "В 1,7 раза быстрее, чем телефон на Snapdragon 8 Gen 3", "Для чего хватит", "4 000"):
            self.assertIn(text, d["html"])
        self.assertEqual(self.client.get("/api/comparison/?score=100").json()["percentile"], 0)  # старое имя параметра
        for bad in ("", "nan", "inf", "-1", "abc"):
            self.assertEqual(self.client.get("/api/comparison/", {"multi": bad}).status_code, 400, bad)
        self.assertEqual(self.client.get("/api/comparison/", {"multi": 4000, "single": "x"}).status_code, 400)
        self.assertEqual(self.client.get("/api/comparison/", {"multi": 0}).status_code, 200)
        r = self.client.get("/api/comparison/", {"multi": 4000, "kind": "<script>", "cpu": "<b>нет</b>"})
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("<script>", r.json()["html"])

    def test_result_page_explains_in_plain_words(self):
        first = self.save(fake("A", k=0.5)).json()
        page = self.client.get(first["url"])
        self.assertContains(page, "Вы первый на сайте")
        self.assertContains(page, "Для чего хватит")
        self.assertNotContains(page, "Высокая производительность")
        self.save_others()
        page = self.client.get(first["url"])
        self.assertContains(page, "Быстрее всех 3 процессоров на сайте")
        self.assertContains(page, "Высокая производительность")
        self.assertContains(page, "В 1,7 раза быстрее, чем телефон на Snapdragon 8 Gen 3")
        self.assertContains(page, "Вы среди других устройств")
        phone = self.client.get(f"/r/{Result.objects.get(name='D').pk}/")
        self.assertContains(phone, "Соцсети, браузер, видео")

    def test_home_starts_empty(self):
        """До нажатия «Начать» видны только заголовок и кнопка; данные о компьютере — в скрытом блоке."""
        html = self.client.get("/").content.decode()
        self.assertIn('id="go"', html)
        self.assertRegex(html, r'<section class="run" id="run" hidden')
        start = html[html.index('id="start"'):html.index('id="run"')]
        for word in ("Потоков", "Графика", "Система", "Память"):
            self.assertNotIn(word, start)

    def test_home_asks_permission_before_load(self):
        """Перед нагрузкой — вопрос с кнопками «Разрешить и начать» / «Не сейчас»; ход теста скрыт до разрешения."""
        html = self.client.get("/").content.decode()
        self.assertRegex(html, r'<section class="panel consent" id="consent" hidden')
        self.assertIn('id="allow"', html)
        self.assertIn('id="deny"', html)
        self.assertRegex(html, r'<section class="panel live" id="live" hidden')
        self.assertIn("bench/js/guess.js", html)
        self.assertIn('"model_rules"', html)

    def test_result_page_shows_ram(self):
        p = fake()
        p["system"]["ram"] = 8
        page = self.client.get(self.save(p).json()["url"])
        self.assertContains(page, "8+ ГБ")


class DatabaseUrlTests(TestCase):
    """DATABASE_URL с Render: понятные ошибки вместо трейсбека, без пароля в тексте ошибки."""
    PG = "postgresql://owner:s3cret@ep-x-pooler.eu-central-1.aws.neon.tech/neondb?sslmode=require&channel_binding=require"

    def test_plain_and_wrapped_connection_strings(self):
        from narod.dburl import config
        for raw in (self.PG, f"  {self.PG}\n", f"'{self.PG}'", f"psql '{self.PG}'", f'"{self.PG}"'):
            d = config(raw, default="sqlite:///x.db", required=True)
            self.assertEqual(d["ENGINE"], "django.db.backends.postgresql", raw)
            self.assertEqual(d["HOST"], "ep-x-pooler.eu-central-1.aws.neon.tech")
            self.assertEqual(d["OPTIONS"]["sslmode"], "require")

    def test_web_link_instead_of_connection_string(self):
        from django.core.exceptions import ImproperlyConfigured
        from narod.dburl import config
        with self.assertRaises(ImproperlyConfigured) as e:
            config("https://console.neon.tech/app/projects/abc?password=s3cret", default="sqlite:///x.db", required=True)
        msg = str(e.exception)
        self.assertIn("postgresql://", msg)
        self.assertIn("https://", msg)
        self.assertNotIn("s3cret", msg)

    def test_empty(self):
        from django.core.exceptions import ImproperlyConfigured
        from narod.dburl import config
        self.assertEqual(config("", default="sqlite:///x.db", required=False)["ENGINE"], "django.db.backends.sqlite3")
        with self.assertRaises(ImproperlyConfigured) as e:
            config("  ", default="sqlite:///x.db", required=True)
        self.assertIn("не задан", str(e.exception))


class ServerTests(TestCase):
    def test_dual_stack_accepts_ipv4_and_ipv6(self):
        """Локальный сервер слушает [::] и принимает подключения и по 127.0.0.1, и по ::1."""
        from django.core.servers.basehttp import WSGIRequestHandler
        srv = DualStackServer(("::", 0), WSGIRequestHandler, ipv6=True)
        port = srv.server_address[1]
        try:
            for host, fam in (("127.0.0.1", socket.AF_INET), ("::1", socket.AF_INET6)):
                with socket.socket(fam, socket.SOCK_STREAM) as c:
                    c.settimeout(3)
                    c.connect((host, port))
        finally:
            srv.server_close()
