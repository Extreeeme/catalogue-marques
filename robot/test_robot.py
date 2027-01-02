import datetime, json, pathlib, sys, unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import robot
from robot import Item

DAY = datetime.date(2027, 4, 1)


def claim(i, rank="normal", ended=False):
    return {"rank": rank, "mainsnak": {"datavalue": {"value": {"id": i}}}, "qualifiers": {"P582": []} if ended else {}}


def brand(name, source="https://fr.wikipedia.org/wiki/X", **more):
    return {"name": name, "source": source, "verifiedOn": "2027-03-01", **more}


class RobotTests(unittest.TestCase):
    def test_configuration_couvre_chaque_groupe(self):
        catalog = json.loads((robot.ROOT / "catalog.json").read_text(encoding="utf-8"))
        config = json.loads((robot.ROOT / "robot/config.json").read_text(encoding="utf-8"))
        self.assertEqual({g["id"] for g in catalog["groups"]}, set(config["groupes"]))

    def test_cle(self):
        self.assertEqual(robot.key("L’Oréal"), robot.key("l'oreal"))
        self.assertNotEqual(robot.key("Mars"), robot.key("Marsatwork"))

    def test_une_marque_ne_peut_pas_imiter_la_memoire(self):
        false = robot.safe("<!-- etat:{} -->") + "\n- " + robot.safe("<!-- etat:{abime} -->")
        self.assertEqual(robot.read_state(robot.with_state(false, {"cles": ["a"]})), {"cles": ["a"]})
        self.assertEqual(robot.read_state(robot.with_state(false, {"cles": []}).replace("\n", "\r\n")), {"cles": []})

    def test_une_reponse_coupee_ne_bloque_pas_le_robot(self):
        catalog = {"groups": [{"id": "a", "name": "A", "brands": [brand("X", "https://exemple.fr/x")]}]}
        broken = mock.Mock(side_effect=robot.http.client.IncompleteRead(b""))
        with mock.patch.object(robot.urllib.request, "urlopen", broken), mock.patch.object(robot.time, "sleep"):
            self.assertEqual(robot.check_other_sources(catalog), ([], ["https://exemple.fr/x"], 1))

    def test_textes_exterieurs_neutralises(self):
        self.assertEqual(robot.safe("a`\n@bob [x](http://y) -->"), "`a' @bob [x](http://y) -->`")
        self.assertEqual(len(robot.safe("x" * 500)), 82)

    def test_marques_absentes(self):
        products = [{"brands": "Vico", "unique_scans_n": 5}, {"brands": ["Brets"], "unique_scans_n": 9},
                    {"brands": "Vico,Autre", "unique_scans_n": 6}, {"brands": "Inconnue, Nestlé"}, {"brands": None}]
        self.assertEqual(robot.rank_missing(products, {"nestle"}), [("vico", "Vico", 2), ("brets", "Brets", 1)])

    def test_proprietaires_actuels_seulement(self):
        entity = {"claims": {"P127": [claim("Q1", ended=True), claim("Q2", "deprecated"), claim("Q3")],
                             "P749": [claim("Q4"), claim("Q5", "preferred")]}}
        self.assertEqual(robot.claim_ids(entity, "P127", "P749"), ["Q3", "Q5"])

    def test_changement_de_proprietaire(self):
        groups = {"a": {"wikidata": ["QA"]}, "b": {"wikidata": ["QB"]}}
        owned = lambda *ids: {"claims": {"P127": [claim(i) for i in ids]}}
        wikidata = robot.Wikidata()
        wikidata.cache = {"Q1": owned("QF"), "QF": owned("QA"), "Q2": owned("QB"), "Q3": owned("QB"), "Q4": {},
                          "QA": {}, "QB": {}}
        stake = [{"groupID": "b"}]
        brands = [brand(n, f"https://fr.wikipedia.org/wiki/{n}") for n in ("Filiale", "Vendue", "Partielle", "Muette")]
        brands[2]["stakes"] = stake
        catalog = {"groups": [{"id": "a", "name": "A", "brands": brands}]}
        ids = {"Filiale": "Q1", "Vendue": "Q2", "Partielle": "Q3", "Muette": "Q4"}
        answer = {t: {"pageprops": {"wikibase_item": q}} for t, q in ids.items()}
        with mock.patch.object(robot, "pages", return_value=answer):
            items, count = robot.check_owners(catalog, groups, wikidata)
        self.assertEqual((count, [i.key for i in items]), (4, ["Q2:QB"]))

    def test_source_qui_ne_cite_plus_la_marque(self):
        catalog = {"groups": [{"id": "a", "name": "A", "brands": [brand("Présente"), brand("Partie"),
                                                           brand("Vente (papier)", nonFoodNames=["Vente"])]}]}
        page = {"title": "X", "revisions": [{"slots": {"main": {"content": "Marques : présente, vente."}}}]}
        with mock.patch.object(robot, "pages", return_value={"X": page}):
            [item] = robot.check_wikipedia_sources(catalog)
        self.assertTrue(item.text.endswith("qui ne cite plus : Partie"))
        with mock.patch.object(robot, "pages", return_value={"X": {"missing": True}}):
            self.assertIn("introuvable", robot.check_wikipedia_sources(catalog)[0].text)

    def test_mots_de_vente_dans_les_seuls_ajouts(self):
        before = "Le groupe rachète A en 2010. Il vend du lait."
        self.assertEqual(robot.sale_words_added(before, before + " Siège à Paris."), [])
        self.assertEqual(robot.sale_words_added(before, before + " En 2027, il cède B."), ["cède"])

    def test_echeances_et_anciennete(self):
        deadlines = [{"date": "2027-03-31", "verifier": "X ?"}, {"date": "2027-06-30", "verifier": "Y ?"}]
        self.assertEqual(len(robot.check_deadlines(DAY, deadlines)), 1)
        catalog = {"groups": [{"id": "a", "name": "A", "brands": [brand("X"), {**brand("Y"), "verifiedOn": "2026-01-01"}]}]}
        self.assertIn("1 marques, dont Y", robot.check_age(DAY, catalog)[0].text)

    def test_seulement_le_nouveau(self):
        items = [Item("marque", "vico", "`Vico`"), Item("page", "u", "Page")]
        body, new = robot.build_report(DAY, items, {"marque:vico"}, ["note"])
        self.assertEqual([i.kind for i in new], ["page"])
        self.assertLess(body.index("## Nouveau"), body.index("Déjà signalé (1)"))

    def test_memoire(self):
        now = datetime.datetime(2027, 4, 1, tzinfo=datetime.timezone.utc)
        previous = {"marque:ancienne", "page:panne", "age:resolu"}
        state = robot.next_state(now, [Item("marque", "a--> b", "")], previous, [("page", "Sources")])
        self.assertEqual(state["cles"], ["marque:a--> b", "marque:ancienne", "page:panne"])
        body = robot.with_state("Rapport", state)
        self.assertEqual(body.count("-->"), 1)
        self.assertEqual(robot.read_state(body), state)

    def test_ignore_les_issues_des_autres(self):
        body = robot.with_state("x", {"cles": []})
        issues = [{"user": {"login": "inconnu"}, "body": body}, {"user": {"login": robot.BOT}, "body": body, "number": 3}]
        with mock.patch.dict("os.environ", GITHUB_REPOSITORY="a/b"), \
                mock.patch.object(robot, "gh", return_value=json.dumps(issues)):
            self.assertEqual(robot.last_issue()["number"], 3)


if __name__ == "__main__":
    unittest.main()
