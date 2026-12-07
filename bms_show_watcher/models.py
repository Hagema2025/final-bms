from dataclasses import asdict, dataclass, field


@dataclass(frozen=True)
class Variant:
    language: str
    format: str
    event_code: str


@dataclass(frozen=True)
class DateOption:
    code: str
    style: str
    selectable: bool


@dataclass
class Show:
    language: str
    format: str
    event_code: str
    venue_code: str
    venue: str
    session_id: str
    date: str
    time: str
    time_code: str = ""
    cutoff: str = ""
    availability: str = ""
    screen: str = ""
    categories: list = field(default_factory=list)

    @property
    def key(self):
        return "|".join((self.date, self.venue_code or self.venue, self.session_id))

    def to_dict(self):
        return asdict(self)
