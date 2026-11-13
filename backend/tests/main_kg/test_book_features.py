"""書誌の著者文字列の前処理（graph/main_kg/book_features.py の parse_creator・split_creators）。

Neo4j には、ここで分けた名前と役割だけが入る（Author.name / WRITTEN_BY.role・order）。"""
import unittest

from graph.main_kg.book_features import normalize_creator_name, parse_creator, split_creators


class ParseCreatorTest(unittest.TestCase):
    def check(self, raw, name, role):
        self.assertEqual(parse_creator(raw), (name, role), raw)

    def test_author_suffix_forms(self):
        for raw in ("村上春樹 [著]", "村上春樹 著", "村上春樹著", "村上春樹（著）", "村上春樹 (著)",
                    "村上春樹【著】", "村上春樹　著", "村上春樹 著者"):
            self.check(raw, "村上春樹", "author")

    def test_translator(self):
        for raw in ("村上春樹 訳", "村上春樹訳", "村上春樹 [訳]", "村上春樹 翻訳", "村上春樹 監訳", "村上春樹 訳者"):
            self.check(raw, "村上春樹", "translator")

    def test_editor(self):
        for raw in ("山田太郎 編", "山田太郎編", "山田太郎 編著", "山田太郎 監修", "山田太郎 責任編集", "山田太郎 編集"):
            self.check(raw, "山田太郎", "editor")

    def test_illustrator(self):
        for raw in ("山田花子 絵", "山田花子 [絵]", "山田花子 イラスト", "山田花子 装画", "山田花子 画"):
            self.check(raw, "山田花子", "illustrator")

    def test_other_author_words(self):
        self.check("山田太郎 原作", "山田太郎", "author")
        self.check("山田太郎ほか著", "山田太郎", "author")
        self.check("山田太郎 共著", "山田太郎", "author")
        self.check("山田太郎 文", "山田太郎", "author")
        self.check("山田太郎 作", "山田太郎", "author")
        self.check("山田太郎 述", "山田太郎", "author")

    def test_name_ending_with_single_char_role_word_is_kept(self):
        # 区切りなしの 作・文・画・絵・述・談 は名前の一部
        self.check("山田理絵", "山田理絵", None)
        self.check("山田耕作", "山田耕作", None)
        self.check("佐藤直文", "佐藤直文", None)
        self.check("山田理絵 絵", "山田理絵", "illustrator")
        self.check("山田耕作 著", "山田耕作", "author")

    def test_no_role_word(self):
        self.check("森博嗣", "森博嗣", None)
        self.check("", "", None)

    def test_role_word_alone_gives_empty_name(self):
        self.assertEqual(parse_creator("著")[0], "")


class NormalizeNameTest(unittest.TestCase):
    def test_space_between_japanese_chars_removed(self):
        for raw in ("大石　哲之", "大石 哲之", "大石  哲之", "大石哲之"):
            self.assertEqual(normalize_creator_name(raw), "大石哲之", raw)
        self.assertEqual(normalize_creator_name("ガルシア　マルケス"), "ガルシアマルケス")

    def test_western_name_space_kept(self):
        self.assertEqual(normalize_creator_name("John  Smith"), "John Smith")
        self.assertEqual(normalize_creator_name("Ｊｏｈｎ　Ｓｍｉｔｈ"), "John Smith")  # 全角も半角に

    def test_space_between_latin_and_japanese_kept(self):
        self.assertEqual(normalize_creator_name("J.K. ローリング"), "J.K. ローリング")

    def test_katakana_middle_dot_kept(self):
        self.assertEqual(normalize_creator_name("ガブリエル・ガルシア＝マルケス"), "ガブリエル・ガルシア=マルケス")

    def test_parse_creator_uses_normalization(self):
        self.assertEqual(parse_creator("大石　哲之"), ("大石哲之", None))
        self.assertEqual(parse_creator("大石 哲之 [著]"), ("大石哲之", "author"))


class SplitCreatorsTest(unittest.TestCase):
    def test_multiple_authors_keep_order(self):
        self.assertEqual(split_creators("岸見一郎, 古賀史健著"), [("岸見一郎", "author"), ("古賀史健", "author")])

    def test_role_spreads_to_preceding_names(self):
        # 役割はまとめて最後の名前に付くことが多い
        self.assertEqual(split_creators("岡本明, 安村通晃, 野島久雄 訳"),
                         [("岡本明", "translator"), ("安村通晃", "translator"), ("野島久雄", "translator")])

    def test_author_and_translator(self):
        self.assertEqual(split_creators("ドナルド・A・ノーマン 著, 岡本明, 安村通晃 訳"),
                         [("ドナルド・A・ノーマン", "author"), ("岡本明", "translator"), ("安村通晃", "translator")])

    def test_author_editor_illustrator(self):
        self.assertEqual(split_creators("山田太郎 著、鈴木一郎 編、佐藤花子 絵"),
                         [("山田太郎", "author"), ("鈴木一郎", "editor"), ("佐藤花子", "illustrator")])

    def test_no_role_means_author(self):
        self.assertEqual(split_creators("森博嗣"), [("森博嗣", "author")])

    def test_list_input(self):
        self.assertEqual(split_creators(["村上春樹 著", "柴田元幸 訳"]),
                         [("村上春樹", "author"), ("柴田元幸", "translator")])

    def test_same_person_written_differently_merges(self):
        self.assertEqual(split_creators("大石　哲之, 大石哲之 [著]"), [("大石哲之", "author")])

    def test_unknown_and_empty_dropped(self):
        self.assertEqual(split_creators("不明"), [])
        self.assertEqual(split_creators(""), [])
        self.assertEqual(split_creators("村上春樹, , 著"), [("村上春樹", "author")])


if __name__ == "__main__":
    unittest.main()
