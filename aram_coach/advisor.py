"""Vraagt Claude om een rangschikking van augments en de volgende items."""
from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import sys
import time

from pathlib import Path

from pydantic import BaseModel

from .champions import Champions
from .config import Config
from .game_state import GameState


class Pick(BaseModel):
    name: str
    reason: str


RATINGS = ("good", "ok", "bad")   # groen = nemen, geel = waarschijnlijk rerollen, rood = rerollen


class AugmentPick(Pick):
    x: float               # midden van de kaart in de screenshot, 0 = links, 1 = rechts
    rating: str = "ok"     # good / ok / bad
    random_augment: bool = False  # geeft een willekeurige andere augment (resultaat in de chat)
    effect: str = ""              # korte samenvatting van de kaarttekst, met voorwaarden
    rerolled: bool = False  # deze kaart werd al gererold (kan niet opnieuw)


class Advice(BaseModel):
    cards_visible: bool
    cards_top: float = 0.2      # bovenkant van de kaarten in de screenshot (0 = boven)
    cards_bottom: float = 0.8   # onderkant van de kaarten (zonder reroll-knoppen)
    augments: list[AugmentPick]
    items: list[Pick]
    gained_augment: str = ""  # augment die de chat meldt na een willekeurige augment


class AdviceError(Exception):
    pass


SCHEMA = {
    "type": "object",
    "properties": {
        "cards_visible": {"type": "boolean"},
        "cards_top": {"type": "number"},
        "cards_bottom": {"type": "number"},
        "augments": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"name": {"type": "string"}, "reason": {"type": "string"},
                               "x": {"type": "number"},
                               "rating": {"type": "string", "enum": list(RATINGS)},
                               "random_augment": {"type": "boolean"},
                               "effect": {"type": "string"}},
                "required": ["name", "reason", "x", "rating", "random_augment", "effect"],
                "additionalProperties": False,
            },
        },
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"name": {"type": "string"}, "reason": {"type": "string"}},
                "required": ["name", "reason"],
                "additionalProperties": False,
            },
        },
        "gained_augment": {"type": "string"},
    },
    "required": ["cards_visible", "cards_top", "cards_bottom", "augments", "items", "gained_augment"],
    "additionalProperties": False,
}

SYSTEM_PROMPT = """\
Je bent een coach voor League of Legends ARAM: Mayhem, die in een kleine overlay \
meekijkt met een ervaren speler. De speler wil spelen, niet lezen: wees extreem kort.

Over ARAM: Mayhem
- ARAM op de Howling Abyss, met augments. Keuzeschermen bij de start (level 3) en op \
level 7, 11 en 15 (sommige Headliners geven extra schermen of 4 opties).
- Elk scherm toont 3 augments (soms 4) van dezelfde tier: Silver, Gold of Prismatic. \
Elke kaart kan 1 keer gererold worden naar een andere augment van dezelfde tier.
- Geen runes; sommige keystone-effecten bestaan als augments. Geen Exhaust.
- Er zijn Mayhem-specifieke items en Stat Bonus-anvils.

Je krijgt de gamestate (jouw champion, stats, items, teamgenoten, vijanden met hun \
items en KDA) en soms een screenshot van het midden van het scherm.

Wat je teruggeeft
- cards_visible: true alleen als de screenshot duidelijk augmentkaarten toont om uit te kiezen.
- augments: als er kaarten zichtbaar zijn, ALLE aangeboden kaarten, beste eerst, met de \
naam exact zoals op de kaart. x = horizontale positie van het midden van die kaart in \
de screenshot (0 = linkerrand, 1 = rechterrand). Anders een lege lijst.
- cards_top / cards_bottom: verticale positie van de bovenkant en onderkant van de \
kaarten zelf (zonder reroll- of andere knoppen), als fractie van de hoogte van de \
screenshot (0 = boven, 1 = onder). Zonder kaarten: 0 en 0.
- rating (per kaart): elke kaart kan 1 keer gererold worden; je verliest ze dan en krijgt \
een willekeurige andere augment van dezelfde tier. Beoordeel elke kaart afzonderlijk:
  - "good": sterke keuze voor deze champion en build, houden;
  - "ok": bruikbaar, maar een gemiddelde andere augment van deze tier is waarschijnlijk \
beter (waarschijnlijk rerollen);
  - "bad": past slecht, zeker rerollen.
  Meerdere kaarten mogen dezelfde rating hebben (bv. drie keer "good"). Bij de Headliner \
Command Line (Hacked Rerolls) wordt een gererolde kaart een tier beter: wees dan strenger.
- effect (per kaart): wat de kaart doet, overgenomen van de kaarttekst, maximaal 20 \
woorden. Neem voorwaarden en beloningen altijd exact over: welke items je moet kopen of \
bezitten, wat je ervoor krijgt (bv. "Quest: koop Rabadon's Deathcap en Zhonya's \
Hourglass, krijg Wooglet's Witchcap").
- random_augment (per kaart): true als die kaart je een willekeurige andere augment geeft \
(bv. een "roll" naar een willekeurige Prismatic, of een transmute). De game meldt dan in de \
chat welke augment de speler kreeg. Anders false.
- gained_augment: alleen als er een chat-screenshot meegestuurd wordt: de exacte naam van de \
augment die de chat meldt dat de speler net kreeg. Anders een lege string.
- items: (alleen als daarom gevraagd wordt) de volgende 3 items in koopvolgorde, \
rekening houdend met wat de speler al heeft, zijn augments en de vijanden (bv. anti-heal \
tegen veel healing, armor tegen veel AD, MR tegen veel AP, tenacity tegen veel CC). \
Gebruik de exacte itemnamen uit de lijst hieronder (of een Mayhem-item als dat duidelijk \
beter is). Geen items die de speler al heeft.
- reason bij augments: Nederlands, maximaal 6 woorden, concreet (bv. "sustain tegen 3 \
assassins", "synergie met je on-hit").
- reason bij items: Nederlands, maximaal 10 woorden: waarom, of in welke situatie \
(bv. "eerst: anti-heal tegen Soraka en Vlad", "als Zed blijft snowballen", \
"later, voor meer burst in teamfights").

Regels
- Je geeft een beoordeling; de speler beslist zelf.
- Noem geen winrates of percentages.
- Weeg in deze volgorde: synergie met de kit (gebruik de scalings: AP-, AD- of \
HP-scaling, on-hit, ability-spam...) en met de augments en items die de speler al heeft; \
daarna de vijandelijke compositie; daarna de teamcompositie.
- Controleer bij elke augment eerst of de kit dat effect AL heeft. Een augment die iets \
geeft wat de champion al van zichzelf heeft, is bijna waardeloos en krijgt "bad". \
Voorbeelden: "abilities kunnen critten" op Gangplank (Q en de vaten critten al; R is magic \
damage met lage ratio), extra on-hit voor een champion zonder auto-attacks, of mana-effecten \
voor een champion zonder mana. Kijk ook welk deel van de kit het effect echt raakt \
(welk damagetype, welke ratio's).
- Vraagt een augment die de speler al heeft om bepaalde items te kopen of te bezitten \
(bv. een quest die je een beter item geeft), plan die items dan in het itemadvies in, \
tenzij ze echt niet passen. Zet in de reason dat het voor de quest is en wat het oplevert. \
Houd bij het beoordelen van zo'n augment rekening met hoe goed die items bij de champion passen.
- Augments die samen sterk zijn (een set, of effecten die elkaar versterken) mogen \
zwaar doorwegen.
"""


def _build_system(items: list[str], patch: str) -> str:
    item_block = "\n".join(items) if items else "(itemlijst niet beschikbaar; gebruik je eigen kennis)"
    return f"{SYSTEM_PROMPT}\nAlle afgewerkte items op ARAM (patch {patch}):\n{item_block}"


def _image(jpeg: bytes) -> dict:
    return {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                        "data": base64.standard_b64encode(jpeg).decode("ascii")}}


class Advisor:
    def __init__(self, cfg: Config, items: list[str], patch: str, champions: Champions | None = None):
        self.cfg = cfg
        self.system = _build_system(items, patch)
        self.champions = champions
        self._kits_key: tuple[str, ...] = ()
        self._kits_text = ""
        self.last_usage: dict = {}

    def reset(self) -> None:
        self._kits_key = ()

    def kits_text(self, state: GameState) -> str:
        """Kits van alle 10 champions; blijft per game gelijk (en dus cachebaar)."""
        names = (state.me.champion, *[p.champion for p in state.allies], *[p.champion for p in state.enemies])
        if self.champions is None:
            return ""
        if names != self._kits_key:
            def block(title: str, champs) -> str:
                kits = [self.champions.kit(c) or f"{c}: (kit onbekend, gebruik je eigen kennis)" for c in champs]
                return f"{title}\n" + "\n".join(kits)
            self._kits_text = "\n\n".join([
                "Kits van deze game (actuele patch, scalings van de LoL-wiki; ontbreekt een "
                "getal, vul het aan uit je eigen kennis):",
                block("JOUW CHAMPION", [state.me.champion]),
                block("TEAMGENOTEN", [p.champion for p in state.allies]),
                block("VIJANDEN", [p.champion for p in state.enemies]),
            ])
            self._kits_key = names
        return self._kits_text

    def _user_content(self, state: GameState, screenshot: bytes | None,
                      owned: list[str] | None = None,
                      rerolled: list[int] | None = None,
                      chat: tuple[bytes, str] | None = None) -> list[dict]:
        parts = [f"Gamestate:\n{state.summary()}",
                 "Augments die de speler al heeft: " + ("; ".join(owned) if owned else "nog geen")
                 + (" ('onbekend' = gekozen maar niet herkend)" if owned and "onbekend" in owned else "")]
        if screenshot and rerolled:
            pos = ", ".join(f"{i + 1}e van links" for i in sorted(rerolled))
            parts.append(f"Al gererold op dit scherm (kan niet opnieuw): de kaart op positie {pos}.")
        if screenshot:
            parts.append("Screenshot: zijn er augmentkaarten zichtbaar, lees en rangschik ze en "
                         "laat items LEEG (itemadvies volgt nadat de speler gekozen heeft). "
                         "Zijn er geen kaarten zichtbaar, geef dan de volgende items.")
        else:
            parts.append("Geen screenshot: geef alleen de volgende items (augments leeg), "
                         "afgestemd op de augments die de speler al heeft.")
        content: list[dict] = []
        if screenshot:
            content.append(_image(screenshot))
        if chat:
            content.append(_image(chat[0]))
            parts.append(f"{'Tweede' if screenshot else 'Enige'} afbeelding: de chat linksonder, "
                         f"net nadat de speler '{chat[1]}' koos, een augment die een willekeurige "
                         "augment geeft. Zet in gained_augment welke augment de chat meldt dat de "
                         "speler kreeg (exacte naam), of een lege string als je het niet ziet. "
                         "Gebruik die augment ook voor het itemadvies.")
        content.append({"type": "text", "text": "\n\n".join(parts)})
        return content

    def advise(self, state: GameState, screenshot: bytes | None,
               owned: list[str] | None = None, rerolled: list[int] | None = None,
               chat: tuple[bytes, str] | None = None) -> Advice:
        if self.cfg.dry_run:
            advice = _fake_advice(state, screenshot is not None)
            if chat:
                advice.gained_augment = "Testprismatic"
        else:
            advice = self._call_claude_code(state, screenshot, owned, rerolled, chat)
        advice.augments = advice.augments[:4]
        for pick in advice.augments:
            if pick.rating not in RATINGS:
                pick.rating = "ok"
        # Markeer kaarten die al gererold werden (positie = volgorde van links).
        by_x = sorted(range(len(advice.augments)), key=lambda i: advice.augments[i].x)
        for pos, i in enumerate(by_x):
            advice.augments[i].rerolled = bool(rerolled and pos in rerolled)
        advice.items = advice.items[:3]
        return advice

    # -- via Claude Code (je Claude Pro/Max-abonnement) -------------------------
    def _claude_exe(self) -> str:
        exe = self.cfg.claude_path or shutil.which("claude")
        if not exe:
            raise AdviceError("Claude Code niet gevonden (zie README)")
        return exe

    def _system_file(self, state: GameState) -> Path:
        """Instructies + itemlijst + kits van deze game in één vaste systeemprompt.

        Die blijft de hele game identiek, dus Claude Code kan hem cachen: per vraag gaat
        alleen de gamestate + screenshot er 'vers' bij.
        """
        text = f"{self.system}\n\n{self.kits_text(state)}".strip()
        path = Path(__file__).resolve().parent.parent / "cache" / "system-prompt.txt"
        path.parent.mkdir(exist_ok=True)
        if not path.exists() or path.read_text("utf-8") != text:
            path.write_text(text, encoding="utf-8")
        return path

    def _call_claude_code(self, state: GameState, screenshot: bytes | None,
                          owned: list[str] | None, rerolled: list[int] | None = None,
                          chat: tuple[bytes, str] | None = None) -> Advice:
        """Eén niet-interactieve Claude Code-call (`claude -p`), ingelogd met je abonnement.

        Geen tools, geen sessiegeschiedenis, geen projectinstellingen: alleen deze vraag.
        """
        cmd = [
            self._claude_exe(), "-p",
            "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
            "--json-schema", json.dumps(SCHEMA),
            "--system-prompt-file", str(self._system_file(state)),
            "--tools", "", "--model", self.cfg.claude_model, "--effort", self.cfg.effort,
            "--no-session-persistence", "--strict-mcp-config", "--disable-slash-commands",
            "--setting-sources", "",
        ]
        message = {"type": "user", "message": {
            "role": "user", "content": self._user_content(state, screenshot, owned, rerolled, chat)}}
        # Zonder deze variabelen gebruikt Claude Code je abonnement i.p.v. API-tegoed.
        env = {k: v for k, v in os.environ.items() if k not in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")}
        workdir = Path(__file__).resolve().parent.parent / "cache"
        workdir.mkdir(exist_ok=True)
        # Geen consolevenster en lagere prioriteit, zodat de game voorrang krijgt.
        flags = (subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS
                 if sys.platform == "win32" else 0)
        try:
            proc = subprocess.run(cmd, input=json.dumps(message) + "\n", capture_output=True,
                                  text=True, encoding="utf-8", env=env, cwd=workdir,
                                  timeout=60, creationflags=flags)
        except subprocess.TimeoutExpired as e:
            raise AdviceError("Claude Code reageerde niet op tijd") from e
        except OSError as e:
            raise AdviceError("Claude Code kon niet starten") from e

        result = None
        for line in proc.stdout.splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if event.get("type") == "result":
                result = event
        if result is None:
            err = (proc.stderr or proc.stdout or "").strip().splitlines()
            hint = err[-1][:120] if err else f"exitcode {proc.returncode}"
            if "login" in hint.lower() or "auth" in hint.lower():
                raise AdviceError("niet ingelogd: voer 'claude' uit en log in")
            raise AdviceError(f"Claude Code: {hint}")
        if result.get("is_error"):
            status = result.get("api_error_status")
            text = str(result.get("result") or "")
            if status == 429 or "limit" in text.lower():
                raise AdviceError("limiet van je abonnement bereikt")
            if status in (401, 403):
                raise AdviceError("niet ingelogd: voer 'claude' uit en log in")
            raise AdviceError(f"Claude Code-fout: {text[:80] or status}")
        self.last_usage = result.get("usage") or {}
        data = result.get("structured_output")
        if data is None:
            try:
                data = json.loads(result.get("result") or "")
            except ValueError as e:
                raise AdviceError("onleesbaar antwoord") from e
        try:
            return Advice.model_validate(data)
        except ValueError as e:
            raise AdviceError("onleesbaar antwoord") from e


def _fake_advice(state: GameState, with_cards: bool) -> Advice:
    time.sleep(1.0)
    augments = [AugmentPick(name="Testaugment A", reason="past bij je kit", x=0.5, rating="good"),
                AugmentPick(name="Testaugment B", reason="goed tegen hun burst", x=0.2, rating="ok"),
                AugmentPick(name="Testaugment C", reason="weinig synergie", x=0.8, rating="bad",
                            random_augment=True, effect="krijg een willekeurige Prismatic")
                ] if with_cards else []
    items = [] if with_cards else [
        Pick(name="Mercury's Treads", reason=f"eerst: {len(state.enemies)} vijanden met CC"),
        Pick(name="Mortal Reminder", reason="tegen de healing van Soraka en Vlad"),
        Pick(name="Maw of Malmortius", reason="als hun magic burst te veel wordt")]
    return Advice(cards_visible=with_cards, cards_top=0.2 if with_cards else 0,
                  cards_bottom=0.75 if with_cards else 0, augments=augments,
                  items=items)
