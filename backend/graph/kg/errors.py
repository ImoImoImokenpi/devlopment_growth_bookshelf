"""知識グラフのリポジトリ層が投げる例外。どれも ValueError の一種。"""


class KgError(ValueError):
    """知識グラフのルールに合わない操作。"""


class MissingUtteranceError(KgError):
    """ルール2: Meaning を発話ID（DERIVED_FROM）なしで作ろうとした。"""


class MeaningShapeError(KgError):
    """ルール3: kind に対して ABOUT_BOOK・EXPRESSES の数が合わない。"""


class NotFoundError(KgError):
    """指定したノードがない。"""


class InvalidStateError(KgError):
    """今の状態ではできない操作（確認済みをもう一度確認する、無効な Meaning を直す など）。"""


class OwnershipError(KgError):
    """利用者が所持していない本を並べる・意味づけに使う。"""


class ForeignUtteranceError(KgError):
    """存在しない発話、ほかの利用者の対話の発話、または持ち主の発言でない（system の）発話を根拠にした。"""


class GroundingError(KgError):
    """ルール5: 確認済み（confirmed）で有効な Meaning 以外を推薦の根拠にした。"""


class ForeignThemeError(KgError):
    """ほかの利用者の意味づけが表しているテーマにつなごうとした（テーマは人ごと）。"""
