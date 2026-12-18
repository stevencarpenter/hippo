"""Shipping prices in cents for three carriers. Weights are in grams."""


def parcelpost_price(weight_g, zone):
    """ParcelPost: 500 g steps, 15% more for each zone above 1, rounded down."""
    if weight_g <= 0:
        raise ValueError("weight must be positive")
    if zone < 1 or zone > 3:
        raise ValueError("unknown zone")
    steps = (weight_g + 499) // 500
    price = 395 + steps * 120
    return price * (100 + 15 * (zone - 1)) // 100


def swiftship_price(weight_g, zone):
    """SwiftShip: 250 g steps, 20% more for each zone above 1, rounded half up, and a
    surcharge above 10 kg."""
    if weight_g <= 0:
        raise ValueError("weight must be positive")
    if zone < 1 or zone > 4:
        raise ValueError("unknown zone")
    steps = (weight_g + 249) // 250
    price = 450 + steps * 70
    price = (price * (100 + 20 * (zone - 1)) + 50) // 100
    if weight_g > 10000:
        price += 1500
    return price


def bulkfreight_price(weight_g, zone):
    """BulkFreight: at least 1 kg, 1 kg steps, cheaper steps above 20 kg, 10% more for
    each zone above 1, rounded down."""
    if weight_g < 1000:
        raise ValueError("weight must be at least 1000 g")
    if zone < 1 or zone > 2:
        raise ValueError("unknown zone")
    steps = (weight_g + 999) // 1000
    if steps > 20:
        price = 2000 + 20 * 300 + (steps - 20) * 200
    else:
        price = 2000 + steps * 300
    return price * (100 + 10 * (zone - 1)) // 100
