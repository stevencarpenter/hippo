from hippo_brain import browser_enrichment, enrichment


def test_every_entity_type_map_value_is_classified():
    identifiers = set(enrichment.IDENTIFIER_ENTITY_TYPES)
    non_identifiers = set(enrichment.NON_IDENTIFIER_ENTITY_TYPES)
    assert identifiers.isdisjoint(non_identifiers)

    for module, required in (
        (enrichment, "SHELL_ENTITY_TYPE_MAP"),
        (browser_enrichment, "BROWSER_ENTITY_TYPE_MAP"),
    ):
        maps = {
            name: value
            for name, value in vars(module).items()
            if name.endswith("_ENTITY_TYPE_MAP") and isinstance(value, dict)
        }
        assert required in maps
        for name, mapping in maps.items():
            assert set(mapping.values()) <= identifiers | non_identifiers, name
