"""User-selected upper slots for missing-price coverage and spread cleaning.

Caps limit expected/fillable slots; they never delete stored prices above them.
"""

CONTRACT_CAPS = {
    'FUT-07-RB': 37,
    'FUT-04-HG': 34,
    'FUT-13-96': 8,
    'FUT-16-BR': 7,
    'FUT-16-KA': 6,
    'FUT-16-NK': 4,
    'FUT-17-M1': 4,
    'FUT-9C-CN': 17,
    'FUT-6D-AD': 6,
    'FUT-24-TP': 5,
    'FUT-17-F<': 39,
}


def expected_max_slot(product_code, observed_maximum):
    return min(observed_maximum, CONTRACT_CAPS.get(product_code, observed_maximum))
