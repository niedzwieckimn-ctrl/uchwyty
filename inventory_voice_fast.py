"""Small deterministic parser and voice phrases for an active count session."""

from dataclasses import dataclass
import re
import unicodedata

from voice_io import normalize_tts_text


_NUMBERS = {
    'zero': 0, 'jeden': 1, 'jedna': 1, 'jedno': 1, 'dwa': 2, 'dwie': 2,
    'trzy': 3, 'cztery': 4, 'piec': 5, 'szesc': 6, 'siedem': 7, 'osiem': 8,
    'dziewiec': 9, 'dziesiec': 10, 'jedenascie': 11, 'dwanascie': 12,
    'trzynascie': 13, 'czternascie': 14, 'pietnascie': 15,
    'szesnascie': 16, 'siedemnascie': 17, 'osiemnascie': 18,
    'dziewietnascie': 19, 'dwadziescia': 20, 'trzydziesci': 30,
    'czterdziesci': 40, 'piecdziesiat': 50, 'szescdziesiat': 60,
    'siedemdziesiat': 70, 'osiemdziesiat': 80, 'dziewiecdziesiat': 90,
    'sto': 100, 'dwiescie': 200, 'trzysta': 300, 'czterysta': 400,
    'piecset': 500, 'szescset': 600, 'siedemset': 700,
    'osiemset': 800, 'dziewiecset': 900,
}
_UNITS = {'szt', 'sztuk', 'sztuki', 'sztuka', 'sztuke'}
_APPROVE = {'tak', 'zatwierdz', 'zapisz'}
_REJECT = {'nie', 'odrzuc'}


def _fold(value):
    text = unicodedata.normalize('NFKD', str(value or '').casefold()).replace('ł', 'l')
    return ''.join(ch for ch in text if not unicodedata.combining(ch))


def normalize_transcript(value):
    """Expand common spoken integers locally; keep product words and identifiers."""
    tokens = [part.strip('.,!?;:…') for part in str(value or '').replace(',', ' ').replace('…', ' ').split()]
    tokens = [part for part in tokens if part]
    result = []
    index = 0
    while index < len(tokens):
        if _fold(tokens[index]) not in _NUMBERS:
            result.append(tokens[index])
            index += 1
            continue
        number = 0
        while index < len(tokens) and _fold(tokens[index]) in _NUMBERS:
            number += _NUMBERS[_fold(tokens[index])]
            index += 1
        result.append(str(number))
    return ' '.join(result)


@dataclass(frozen=True)
class VoiceCommand:
    kind: str
    product: str = ''
    product_without_count: str = ''
    quantity: int | None = None
    decision: str = ''
    raw_transcript: str = ''
    interpretations: tuple[tuple[str, int], ...] = ()
    quantity_options: tuple[int, ...] = ()
    selection_index: int | None = None


def _spoken_number(parts):
    if not parts or any(_fold(part) not in _NUMBERS for part in parts):
        return None
    numbers = [_NUMBERS[_fold(part)] for part in parts]
    for left, right in zip(numbers, numbers[1:]):
        if not (left >= 100 and 0 < right < 100 or left >= 20 and 0 < right < 10):
            return None
    return sum(numbers)


def _trailing_number_interpretations(value):
    """Split a final spoken-number run between product variant and counted qty.

    The catalog decides which split is valid. This prevents e.g. 128 + 8 from
    being flattened into 136 before the product identity is known.
    """
    parts = [part.strip('.,!?;:…') for part in str(value or '').replace(',', ' ').replace('…', ' ').split()]
    parts = [part for part in parts if part]
    has_units = bool(parts and _fold(parts[-1]) in _UNITS)
    if has_units:
        parts.pop()
    if parts and _fold(parts[0]) == 'mam' and (len(parts) < 2 or _fold(parts[1]) not in _NUMBERS):
        parts.pop(0)
    start = len(parts)
    while start and _fold(parts[start - 1]) in _NUMBERS:
        start -= 1
    run = parts[start:]
    if len(run) < 2 or not parts[:start]:
        return (), ''
    # "mam" already separates the SKU attributes from a multi-word count.
    if _fold(parts[start - 1]) == 'mam' and _spoken_number(run) is not None:
        return (), ''
    options = []
    for split in range(len(run) - 1, -1, -1):
        product_number = _spoken_number(run[:split]) if split else None
        quantity = _spoken_number(run[split:])
        if quantity is None or (split and product_number is None):
            continue
        product_parts = parts[:start] + ([str(product_number)] if product_number is not None else [])
        product = normalize_transcript(' '.join(product_parts))
        if product and re.search(r'[A-Za-zÀ-ž]', product):
            options.append((product, quantity))
    full_number = _spoken_number(run) if not has_units else None
    full_product = normalize_transcript(' '.join(parts[:start] + [str(full_number)])) if full_number is not None else ''
    return tuple(dict.fromkeys(options)), full_product


def parse(value):
    raw_transcript = str(value or '')
    text = normalize_transcript(raw_transcript)
    folded = ' '.join(_fold(text).split())
    if folded in {'konczymy na dzis', 'na dzis koniec', 'przerwa', 'wstrzymaj liczenie',
                  'wstrzymaj remanent', 'przerwij liczenie'}:
        return VoiceCommand('pause', raw_transcript=raw_transcript)
    if folded in {'wznow liczenie', 'wznow remanent', 'wracamy do liczenia', 'kontynuuj liczenie'}:
        return VoiceCommand('resume', raw_transcript=raw_transcript)
    if folded in {'ile czasu liczymy', 'jak dlugo liczymy', 'ile czasu trwal remanent',
                  'ile czasu liczenia', 'jak dlugo trwa remanent'}:
        return VoiceCommand('elapsed', raw_transcript=raw_transcript)
    selections = {
        'pierwsza':0, 'pierwszy':0, 'te pierwsza':0, 'ten pierwszy':0, 'pierwszy wariant':0,
        'druga':1, 'drugi':1, 'te druga':1, 'ten drugi':1, 'drugi wariant':1,
        'trzecia':2, 'trzeci':2, 'te trzecia':2, 'ten trzeci':2, 'trzeci wariant':2,
        'czwarta':3, 'czwarty':3, 'te czwarta':3, 'ten czwarty':3, 'czwarty wariant':3,
    }
    if folded in selections:
        return VoiceCommand('selection', selection_index=selections[folded], raw_transcript=raw_transcript)
    unit = r'(?:\s+szt(?:uk|uki|uka|uke)?)?'
    # Explicit correction/addition applies to the count, never to a product's spacing.
    # Keep the product prefix so a combined utterance does not inherit an old item.
    additive = re.fullmatch(r'(.*?)\b(?:mam\s+)?(\d{1,7})' + unit
        + r'\s+(?:nie\s+)?(?:mam\s+)?jeszcze\s+(\d{1,7})' + unit, folded)
    correction = re.fullmatch(r'(.*?)\b(?:mam\s+)?(\d{1,7})' + unit
        + r'\s+(?:poprawka|jednak|nie(?:\s+jednak)?)\s+(?:mam\s+)?(\d{1,7})' + unit, folded)
    corrected = additive or correction
    if corrected:
        product = corrected[1].strip()
        quantity = int(corrected[3]) + (int(corrected[2]) if additive else 0)
        return VoiceCommand('product' if product else 'quantity', product=product,
            product_without_count=product, quantity=quantity, raw_transcript=raw_transcript)
    ambiguous = re.fullmatch(r'(.*?)\b(\d{1,7})\s+czy\s+(\d{1,7})' + unit, folded)
    if ambiguous:
        product = re.sub(r'\bmam\s*$', '', ambiguous[1]).strip()
        options = tuple(dict.fromkeys((int(ambiguous[2]), int(ambiguous[3]))))
        return VoiceCommand('product' if product else 'quantity_ambiguous', product=product,
            product_without_count=product, quantity_options=options, raw_transcript=raw_transcript)
    interpretations, full_product = _trailing_number_interpretations(raw_transcript)
    if interpretations:
        product, quantity = interpretations[0]
        return VoiceCommand('product', product=full_product or product, product_without_count=product,
                            quantity=quantity, raw_transcript=raw_transcript,
                            interpretations=interpretations)
    if folded in {'nastepny', 'nastepny produkt', 'dalej'}:
        return VoiceCommand('next', raw_transcript=raw_transcript)
    if folded in {'koniec remanentu', 'zakoncz remanent'}:
        return VoiceCommand('complete', raw_transcript=raw_transcript)
    if folded in {'robimy remanent', 'rozpocznij remanent', 'remanent'}:
        return VoiceCommand('start', raw_transcript=raw_transcript)
    if folded in _APPROVE | _REJECT:
        return VoiceCommand('decision', decision='approve' if folded in _APPROVE else 'reject',
                            raw_transcript=raw_transcript)
    if not text or len(text) > 120:
        return None
    counted = re.fullmatch(r'(?:na polce (?:jest|lezy mi tylko)|jest ich tylko|naliczylem) (\d{1,7})(?: sztuk)?', folded)
    if counted:
        return VoiceCommand('quantity', quantity=int(counted[1]), raw_transcript=raw_transcript)
    words = text.split()
    location_count = [_fold(word) for word in words[:3]] == ['mam', 'na', 'polce']
    if location_count:
        words = words[3:]
    if words and _fold(words[0]) == 'sprawdz':
        words.pop(0)
        if words and _fold(words[0]) in {'produkt', 'produkty'}:
            words.pop(0)
    if (words and _fold(words[0]) == 'mam' and len(words) > 1
            and not words[1].isdigit()):
        words.pop(0)
    if words and _fold(words[-1]) in _UNITS:
        words.pop()
    if not words:
        return None
    if len(words) == 1 and words[0].isdigit() and len(words[0]) <= 7:
        return VoiceCommand('quantity', quantity=int(words[0]), raw_transcript=raw_transcript)
    if len(words) == 1 and words[0].isdigit() and 8 <= len(words[0]) <= 14:
        return VoiceCommand('product', product=words[0], raw_transcript=raw_transcript)
    # STT often puts the counted amount before the product, or after "mam".
    # Remove only these explicit count phrases; product numbers remain intact.
    quantity = None
    product_words = words
    if (len(words) >= 2 and _fold(words[0]) in {'mam', 'policzylem', 'policzylam', 'policzono'}
            and words[1].isdigit() and len(words[1]) <= 7):
        quantity = int(words[1])
        offset = 2
        if offset < len(words) and _fold(words[offset]) in _UNITS:
            offset += 1
        if [_fold(word) for word in words[offset:offset + 2]] == ['na', 'stanie']:
            offset += 2
        product_words = words[offset:]
    elif (len(words) >= 3 and _fold(words[-2]) == 'mam'
          and words[-1].isdigit() and len(words[-1]) <= 7):
        quantity = int(words[-1])
        product_words = words[:-2]
    elif (len(words) >= 4 and [_fold(word) for word in words[-3:-1]] == ['na', 'polce']
          and words[-1].isdigit() and len(words[-1]) <= 7):
        quantity = int(words[-1])
        product_words = words[:-3]
    if quantity is not None:
        product = ' '.join(product_words)
        if not product:
            return VoiceCommand('quantity', quantity=quantity, raw_transcript=raw_transcript)
        if (not re.fullmatch(r'[\w .-]{3,100}', product)
                or not re.search(r'[A-Za-zÀ-ž]', product)):
            return None
        return VoiceCommand('product', product=product,
                            product_without_count=product, quantity=quantity,
                            raw_transcript=raw_transcript)
    product = ' '.join(words)
    if not re.fullmatch(r'[\w .-]{3,100}', product) or not re.search(r'[A-Za-zÀ-ž]', product):
        return None
    if len(words) > 1 and words[-1].isdigit() and len(words[-1]) <= 7:
        return VoiceCommand('product', product=' '.join(words[:-1]) if location_count else product,
                            product_without_count=' '.join(words[:-1]),
                            quantity=int(words[-1]), raw_transcript=raw_transcript)
    return VoiceCommand('product', product=product, raw_transcript=raw_transcript)


def difference_prompt(expected_quantity, difference):
    return normalize_tts_text(f'Różnica {int(difference):+d}. Zatwierdzić?')
