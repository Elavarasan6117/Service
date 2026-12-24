import pytest

from app.crm.service import coordinates


@pytest.mark.parametrize(
    ("latitude", "longitude", "expected"),
    [
        ("12.9673875", "80.72404688", {"latitude": 12.9673875, "longitude": 80.72404688}),
        (" 12.9225625 ", " 80.6818125 ", {"latitude": 12.9225625, "longitude": 80.6818125}),
        ("13.4267375", "80.34185938", {"latitude": 13.4267375, "longitude": 80.34185938}),
        ("-", "-", None),
        ("12.9673875", "", None),
        ("latitude", "longitude", None),
        ("NULL", "undefined", None),
        ("90.00001", "180.00001", None),
    ],
)
def test_sheet_coordinates_parse_and_validate(latitude, longitude, expected):
    fields = (("LATITUDE", latitude), ("LONGITUDE", longitude))
    assert coordinates(fields) == expected
