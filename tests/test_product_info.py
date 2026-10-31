from quickpuff.product_info import family_of, get_product_info, is_unsupported, product_code_from_serial


class TestLookup:
    def test_by_product_code(self):
        info = get_product_info(product_code=71)
        assert info is not None
        assert info.marketing_name == "Onyx"
        assert info.type == "peach"

    def test_by_model_code_when_product_code_is_unknown(self):
        assert get_product_info(product_code=9999, model_code=17).marketing_name == "Flourish"

    def test_product_code_takes_precedence(self):
        assert get_product_info(product_code=72, model_code=17).marketing_name == "Pearl"

    def test_unknown_codes_return_none(self):
        assert get_product_info(product_code=9999) is None
        assert get_product_info() is None

    def test_to_dict_carries_a_display_label(self):
        data = get_product_info(product_code=71).to_dict()
        assert data["label"] == "Peak Pro Onyx"
        assert isinstance(data["model_codes"], list)


class TestProxy:
    def test_proxy_is_found_by_family_and_serial_product_code(self):
        info = get_product_info(product_code=12, model_code=0, family="proxy")
        assert info.marketing_name == "Onyx Core"
        assert info.to_dict()["label"] == "Proxy Onyx Core"
        assert info.to_dict()["family"] == "proxy"

    def test_proxy_model_codes_never_shadow_the_peak(self):
        # Proxy model codes 0-2 are also Peak Pro model codes.
        assert get_product_info(model_code=0).type == "pikachu"
        assert get_product_info(model_code=2, family="proxy").marketing_name == "Pine"

    def test_peak_labels_and_family(self):
        data = get_product_info(product_code=79).to_dict()
        assert data["label"] == "Peak Pro Onyx"
        assert data["family"] == "peak"

    def test_product_code_comes_from_the_serials_first_two_digits(self):
        assert product_code_from_serial("12345ABC") == 12
        assert product_code_from_serial("X1") is None
        assert product_code_from_serial("") is None
        assert product_code_from_serial(None) is None

    def test_family_of(self):
        assert family_of({"family": "proxy"}) == "proxy"
        assert family_of({"family": "peak"}) == "peak"
        assert family_of({}) == "peak"
        assert family_of(None) == "peak"


class TestUnsupported:
    def test_pivot_is_rejected_by_name(self):
        assert is_unsupported({"name": "PIVOT"})
        assert is_unsupported({"device_name": "Puffco Pivot"})

    def test_peak_and_proxy_are_supported(self):
        assert not is_unsupported({"label": "Peak Pro Onyx", "type": "peach"})
        assert not is_unsupported({"label": "Proxy Onyx Core", "type": "toad"})
        assert not is_unsupported({"device_name": "Proxy 03764 CORE"})

    def test_missing_info_is_supported(self):
        assert not is_unsupported(None)
        assert not is_unsupported({})
        assert not is_unsupported(get_product_info(product_code=71))
