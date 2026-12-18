"""
The cards of the dashboards. A card belongs to a module: its own one, which its class declares (`AbstractModule.card`),
or one it adds while it runs (`AbstractModule.add_card`).
"""
import dataclasses
import logging
from collections.abc import Callable
from typing import Any

# Internal imports.
import config
import utils.logging
from models.validations import Range, ValidationError, validate_module

logger = logging.getLogger(config.APP_NAME.lower() + '.' + __name__)
"""The logger instance."""

INPUT_CARD_TYPES: frozenset[str] = frozenset({
    "alarm_list", "approval", "button", "chat", "keyboard_control", "push_to_talk", "switch"})
"""
The types of cards which take input. What a user enters is sent to the module whose id the card has, so only the own
card of a module can be one of them.
"""

CARD_TYPES: frozenset[str] = INPUT_CARD_TYPES | {
    "andon", "audio", "bar", "clock", "data_view", "html", "iframe", "image", "markdown", "point_cloud", "progress",
    "scatter", "share", "table", "text", "text_advanced", "threshold", "toast", "xy_list", "xy_single", "xyz_list",
    "y_list"}
"""
The types of cards the dashboard can draw. The frontend has a widget for each (`WIDGETS` in its `widget.tsx`), so a new
type goes into both.
"""

CARD_LISTENERS: list[Callable[["Card"], None]] = []
"""
Called with a card after every change of what it shows (`Card.content`), on the thread that made the change.

How the dashboard learns that a card changed, rather than reading every card over and over. A listener has to return
at once - it runs inside the module's own processing - and one that raises is logged and skipped.
"""


@dataclasses.dataclass
class CardSettings:
    """
    What a card a module adds is called, and where it goes.

    The own card of a module has the configuration of the module instead, whose parameters have the same names. These
    are checked and converted in the same way.

    :raises ValidationError: If a setting is not valid, with a list of the errors.
    """
    dashboard: str = dataclasses.field(
        metadata=dict(description="The dashboard the card is on.",
                      required=True),
        default="Default")
    name: str = dataclasses.field(
        metadata=dict(description="The title of the card.",
                      required=True),
        default="")
    description: str = dataclasses.field(
        metadata=dict(description="What the card shows.",
                      required=True),
        default="")
    width: float = dataclasses.field(
        metadata=dict(description="The width in twelfths of the dashboard's width, in half steps (e.g. 4 or 4.5).",
                      required=True,
                      validate=Range(min=1, max=12, exclusive=False)),
        default=8)
    height: int = dataclasses.field(
        metadata=dict(description="The height in rows.",
                      required=True,
                      validate=Range(min=1, max=50, exclusive=False)),
        default=6)
    show_event: bool = dataclasses.field(
        metadata=dict(description="Whether the card is highlighted when it shows something new.",
                      required=True),
        default=True)
    start_priority: int = dataclasses.field(
        metadata=dict(description="The place of the card among the others of its dashboard, higher first.",
                      required=True),
        default=0)

    def __post_init__(self):
        validate_module(self)


CARD_FIELDS: tuple[str, ...] = tuple(field.name for field in dataclasses.fields(CardSettings))
"""The settings `Card.show` puts on a card, each one the settings of the card have."""


def check_added_type(card_type: str):
    """
    Check the type of a card a module adds: one the dashboard can draw, and which takes no input.

    :param card_type: The type of the card.
    :raises ValidationError: If a module can not add a card of this type, with a list of the errors.
    """
    if card_type in INPUT_CARD_TYPES:
        raise ValidationError(["A card of the type '{0}' takes input, which is sent to a module of its own. Put the "
                               "module showing it into the configuration instead of adding the card."
                               .format(card_type)])
    if card_type not in CARD_TYPES:
        raise ValidationError(["There is no card of the type '{0}'. Possible are: '{1}'."
                               .format(card_type, "', '".join(sorted(CARD_TYPES - INPUT_CARD_TYPES)))])


class Card:
    """
    A card of a module on a dashboard.

    :param card_id: The id of the card, which no other card has.
    :param card_type: The type of the card (`"bar"`, `"image"`, ...), which decides how the dashboard draws it.
    :param settings: What it is called and where it goes: the configuration of its module, or `CardSettings`. Read
        whenever the card is shown or laid out, so a change of it is followed.
    """

    def __init__(self, card_id: str, card_type: str, settings: Any):
        self.id = card_id
        self.type = card_type
        self.settings = settings
        self.version: int = 0
        """How often `content` changed. A new value means a new picture."""
        self._content: dict[str, Any] | None = None

    @property
    def content(self) -> dict[str, Any] | None:
        """
        What the card shows: None while it shows nothing.

        Set as a whole, by `show` and `clear`. Each change counts in `version` and is announced to `CARD_LISTENERS`,
        which shows it on the dashboard at once; a change in place shows only with the dashboard's next check of the
        card, up to a second later (see `dashboard_cards.py` of the interface).
        """
        return self._content

    @content.setter
    def content(self, value: dict[str, Any] | None):
        self._content = value
        self.version += 1
        for listener in list(CARD_LISTENERS):
            try:
                listener(self)
            except Exception as e:
                logger.warning("A listener of the card {0} failed: {1}".format(self.describe(), str(e)),
                               exc_info=config.EXC_INFO)

    def describe(self) -> str:
        """
        Names the card in log messages (see `utils.logging.describe_configuration`): its id, followed by the module name
        if it is the own card of a module, and its title, if any.

        :returns: The description of the card.
        """
        return utils.logging.describe_configuration({"id": self.id,
                                                     "module_name": getattr(self.settings, "module_name", None),
                                                     "name": getattr(self.settings, "name", None)})

    def show(self, **fields):
        """
        Show something on the card, in place of what it showed.

        The card gets its id and type and each of `CARD_FIELDS` its settings have, then the fields given here. A field
        given here wins over one of the settings, except `id` and `type`, which the dashboard goes by.

        :param fields: What a card of this type shows.
        """
        content = {"id": self.id, "type": self.type}
        for name in CARD_FIELDS:
            if hasattr(self.settings, name):
                content[name] = getattr(self.settings, name)
        content.update({key: value for key, value in fields.items() if key not in ("id", "type")})
        self.content = content

    def clear(self):
        """
        Take back what the card shows: `content` is None until the next `show`. The dashboard does not blank a card for
        it: a card shown already keeps its last picture until then.
        """
        self.content = None
