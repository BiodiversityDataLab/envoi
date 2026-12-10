from __future__ import annotations

import io
import json

import pandas as pd
import pytest

from envoi import list_reducers
from envoi._config_parsing import _as_config_list, _parse_run_configs
from envoi.catalog import load_catalogs, load_defaults
from envoi.extract import _DEFAULT_CATALOGS
from envoi_webapp import helpers
from envoi_webapp.helpers import (
    RASTER_OUTPUT,
    TABULAR_OUTPUT,
    DatasetSelection,
    build_run_config,
    dataset_catalog,
    normalize_crs,
    parse_window_sizes,
    permissible_statistics_for_dataset,
    read_points_csv,
    redact_credential_secrets,
    validate_output_dir,
    validate_points_dataframe,
    validate_service_account_json,
)


def _points_df() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "occurrenceID": ["a", "b"],
            "decimalLatitude": [59.1, 59.2],
            "decimalLongitude": [18.1, 18.2],
        }
    )


def _credential_bytes() -> bytes:
    return json.dumps(
        {
            "type": "service_account",
            "project_id": "demo",
            "private_key_id": "private-key-id",
            "private_key": "-----BEGIN PRIVATE KEY-----\nPRIVATEKEY\n-----END PRIVATE KEY-----\n",
            "client_email": "svc@example.iam.gserviceaccount.com",
            "client_id": "123",
            "token_uri": "https://oauth2.googleapis.com/token",
            "client_x509_cert_url": (
                "https://www.googleapis.com/robot/v1/metadata/x509/"
                "svc%40example.iam.gserviceaccount.com"
            ),
        }
    ).encode("utf-8")


def test_validate_points_dataframe_accepts_optional_date_absent():
    result = validate_points_dataframe(_points_df())

    assert result.row_count == 2
    assert result.has_date is False
    assert "occurrenceID" in result.columns


def test_validate_points_dataframe_rejects_missing_gbif_columns():
    with pytest.raises(ValueError, match="missing required column"):
        validate_points_dataframe(pd.DataFrame({"x": [1], "y": [2]}))


@pytest.mark.parametrize("infinite_value", [float("inf"), float("-inf"), "inf"])
def test_validate_points_dataframe_rejects_infinite_coordinates(infinite_value):
    """An infinite coordinate, also as the text "inf", is rejected at upload."""
    df = _points_df()
    df["decimalLongitude"] = [18.1, infinite_value]

    with pytest.raises(
        ValueError, match="Column 'decimalLongitude' contains infinite coordinate values"
    ):
        validate_points_dataframe(df)


def test_validate_points_dataframe_rejects_duplicate_occurrence_ids():
    """Raster output names one tile per occurrenceID, so duplicates lose data.

    Catching it at upload time means the user sees the problem while they are
    still looking at their CSV, instead of partway through an extraction run.
    """
    df = _points_df()
    df["occurrenceID"] = ["a", "a"]

    with pytest.raises(ValueError, match="duplicate values"):
        validate_points_dataframe(df)


def test_validate_points_dataframe_rejects_blank_occurrence_ids():
    df = _points_df()
    df["occurrenceID"] = ["a", "  "]

    with pytest.raises(ValueError, match="missing or blank"):
        validate_points_dataframe(df)


def test_validate_points_dataframe_accepts_unusual_but_unique_ids():
    """URL-style occurrenceIDs are valid input — they get sanitized, not rejected."""
    df = _points_df()
    df["occurrenceID"] = ["http://arctos.database.museum/guid/A:1", "urn:catalog:MO:2"]

    assert validate_points_dataframe(df).row_count == 2


def test_normalize_crs_accepts_epsg_variants():
    assert normalize_crs("") == "EPSG:4326"
    assert normalize_crs("4326") == "EPSG:4326"
    assert normalize_crs("epsg:3006") == "EPSG:3006"


def test_normalize_crs_rejects_invalid_crs():
    with pytest.raises(ValueError, match="Invalid CRS"):
        normalize_crs("not-a-crs")


def test_validate_output_dir_creates_and_checks_writable_path(tmp_path):
    output_dir = validate_output_dir(tmp_path / "outputs")

    assert output_dir.exists()
    assert output_dir.is_dir()


def test_parse_window_sizes_accepts_comma_separated_positive_integers():
    assert parse_window_sizes("100, 250;500") == (100, 250, 500)


@pytest.mark.parametrize("delimiter", [",", ";", "\t", " "])
def test_read_points_csv_infers_common_delimiters(delimiter):
    raw = (
        f"occurrenceID{delimiter}decimalLatitude{delimiter}decimalLongitude\n"
        f"a{delimiter}59.1{delimiter}18.1\n"
    )

    result = read_points_csv(io.StringIO(raw))

    assert list(result.columns) == ["occurrenceID", "decimalLatitude", "decimalLongitude"]
    assert result.loc[0, "occurrenceID"] == "a"


def test_build_run_config_tabular():
    rows = [
        DatasetSelection(
            dataset="dem_copernicus_glo30",
            output_type=TABULAR_OUTPUT,
            window_sizes=(100, 250),
            statistics=("mean", "std"),
        )
    ]

    config = build_run_config(rows)

    assert config == [
        {
            "batch_id": "extract_01_dem_copernicus_glo30",
            "datasets": ["dem_copernicus_glo30"],
            "settings": {
                "output_type": "tabular",
                "window_size_m": [100, 250],
                "statistics": ["mean", "std"],
                "output_file_format": "csv",
            },
        }
    ]


def test_build_run_config_point_only_uses_zero_window_sentinel():
    rows = [
        DatasetSelection(
            dataset="dem_copernicus_glo30",
            output_type=TABULAR_OUTPUT,
            window_sizes=(0,),
            statistics=("point",),
        )
    ]

    config = build_run_config(rows)

    assert config[0]["settings"] == {
        "output_type": "tabular",
        "window_size_m": 0,
        "statistics": ["point"],
        "output_file_format": "csv",
    }


def test_build_run_config_combines_point_and_window_statistics():
    rows = [
        DatasetSelection(
            dataset="dem_copernicus_glo30",
            output_type=TABULAR_OUTPUT,
            window_sizes=(200,),
            statistics=("mean", "point"),
        )
    ]

    config = build_run_config(rows)

    assert config[0]["settings"]["window_size_m"] == 200
    assert config[0]["settings"]["statistics"] == ["mean", "point"]


def test_build_run_config_raster_uses_10m_resampling_and_no_statistics():
    rows = [
        DatasetSelection(
            dataset="dem_copernicus_glo30",
            output_type=RASTER_OUTPUT,
            window_sizes=(200,),
            statistics=("mean",),
        )
    ]

    config = build_run_config(rows)

    assert config[0]["settings"] == {
        "output_type": "raster",
        "window_size_m": 200,
        "resample_m": 10,
    }


def test_build_run_config_mixes_output_types_per_row():
    """Each row keeps its own output type and settings, and batch IDs follow row order."""
    rows = [
        DatasetSelection(
            dataset="dem_copernicus_glo30",
            output_type=RASTER_OUTPUT,
            window_sizes=(200, 500),
        ),
        DatasetSelection(
            dataset="dem_copernicus_glo30",
            output_type=TABULAR_OUTPUT,
            window_sizes=(100,),
            statistics=("mean", "point"),
        ),
        DatasetSelection(
            dataset="worldclim_bio",
            output_type=RASTER_OUTPUT,
            window_sizes=(1000,),
        ),
    ]

    config = build_run_config(rows)

    assert config == [
        {
            "batch_id": "extract_01_dem_copernicus_glo30",
            "datasets": ["dem_copernicus_glo30"],
            "settings": {
                "output_type": "raster",
                "window_size_m": [200, 500],
                "resample_m": 10,
            },
        },
        {
            "batch_id": "extract_02_dem_copernicus_glo30",
            "datasets": ["dem_copernicus_glo30"],
            "settings": {
                "output_type": "tabular",
                "window_size_m": 100,
                "statistics": ["mean", "point"],
                "output_file_format": "csv",
            },
        },
        {
            "batch_id": "extract_03_worldclim_bio",
            "datasets": ["worldclim_bio"],
            "settings": {
                "output_type": "raster",
                "window_size_m": 1000,
                "resample_m": 10,
            },
        },
    ]


def test_build_run_config_output_passes_the_run_config_parser_of_extract():
    """Every run config that the web app builds passes the strict run-config parser of extract().

    The parser rejects keys that it does not know. The rows cover each dataset
    that the web app lists, with each window statistic that the page offers
    for it plus the point value, a point-only row, and a raster row.
    """
    dataset_catalog.cache_clear()
    try:
        catalog = dataset_catalog()
    finally:
        # Later tests read the catalog again.
        dataset_catalog.cache_clear()
    assert len(catalog) > 0
    rows = []
    for dataset, entry in catalog.items():
        # As on the page: "point" is a separate choice, not a window statistic.
        window_statistics = tuple(
            reducer
            for reducer in permissible_statistics_for_dataset(entry, list_reducers())
            if reducer != "point"
        )
        rows += [
            DatasetSelection(dataset, TABULAR_OUTPUT, (100, 500), (*window_statistics, "point")),
            DatasetSelection(dataset, TABULAR_OUTPUT, (0,), ("point",)),
            DatasetSelection(dataset, RASTER_OUTPUT, (200,)),
        ]
    run_configs = build_run_config(rows)

    # The same parse step as in extract(), with the catalog that extract() loads.
    all_run_settings = _parse_run_configs(
        _as_config_list(run_configs),
        load_defaults(),
        load_catalogs(_DEFAULT_CATALOGS)["datasets"],
    )

    assert [run_settings.batch_id for run_settings in all_run_settings] == [
        run_config["batch_id"] for run_config in run_configs
    ]


@pytest.mark.parametrize("output_type", ["", "Tabular", "csv"])
def test_build_run_config_rejects_unknown_row_output_type(output_type):
    """A row with an output type other than tabular or raster raises and names the row."""
    rows = [
        DatasetSelection(
            dataset="dem_copernicus_glo30",
            output_type=TABULAR_OUTPUT,
            window_sizes=(100,),
            statistics=("mean",),
        ),
        DatasetSelection(
            dataset="dem_copernicus_glo30",
            output_type=output_type,
            window_sizes=(100,),
        ),
    ]

    with pytest.raises(
        ValueError, match="Dataset row 2: output type must be 'tabular' or 'raster'"
    ):
        build_run_config(rows)


def test_permissible_statistics_for_continuous_dataset_excludes_categorical_only_reducers():
    reducers = ("mean", "std", "mode", "count", "class_count", "class_fraction")

    result = permissible_statistics_for_dataset({"data_type": "continuous"}, reducers)

    assert result == ("mean", "std", "mode", "count")


def test_permissible_statistics_for_categorical_dataset_excludes_continuous_only_reducers():
    reducers = ("mean", "std", "mode", "count", "class_count", "class_fraction")

    result = permissible_statistics_for_dataset({"data_type": "categorical"}, reducers)

    assert result == ("mode", "count", "class_count", "class_fraction")


def test_validate_service_account_json_rejects_bad_shape():
    with pytest.raises(ValueError, match="service account"):
        validate_service_account_json(b'{"type": "authorized_user"}')


def test_validate_service_account_json_accepts_a_complete_key():
    """A key with type, client_email, private_key, and token_uri passes and is returned."""
    assert validate_service_account_json(_credential_bytes())["client_email"] == (
        "svc@example.iam.gserviceaccount.com"
    )


def test_validate_service_account_json_rejects_a_key_without_token_uri():
    """A key without token_uri is rejected, and the message names the field but no key values."""
    key = json.loads(_credential_bytes())
    del key["token_uri"]

    with pytest.raises(ValueError, match="Missing field\\(s\\): token_uri") as excinfo:
        validate_service_account_json(json.dumps(key).encode("utf-8"))

    assert "PRIVATEKEY" not in str(excinfo.value)
    assert "svc@example.iam.gserviceaccount.com" not in str(excinfo.value)


@pytest.mark.parametrize(
    "raw_key",
    [
        # Cut-off JSON: JSONDecodeError keeps the whole text in .doc.
        _credential_bytes()[:-2],
        # Not UTF-8: UnicodeDecodeError keeps the whole bytes in .object.
        b"\xff" + _credential_bytes(),
    ],
    ids=["cut_off_json", "not_utf8"],
)
def test_validate_service_account_json_error_has_no_chained_key_text(raw_key):
    """An unreadable key gives an error with no cause or context, so no chain carries the key."""
    with pytest.raises(ValueError, match="Invalid service account JSON") as excinfo:
        validate_service_account_json(raw_key)

    assert excinfo.value.__cause__ is None
    assert excinfo.value.__context__ is None


def test_redact_credential_secrets_removes_key_material():
    payload = _credential_bytes()
    message = (
        "failed with PRIVATEKEY and svc@example.iam.gserviceaccount.com "
        f"inside {payload.decode('utf-8')}"
    )

    safe_message = redact_credential_secrets(message, payload)

    assert "PRIVATEKEY" not in safe_message
    assert "svc@example.iam.gserviceaccount.com" not in safe_message
    assert payload.decode("utf-8") not in safe_message


def test_redact_credential_secrets_removes_the_encoded_email_and_certificate_url():
    """The URL-encoded client email and the certificate URL are redacted too."""
    payload = _credential_bytes()
    message = (
        "certificate https://www.googleapis.com/robot/v1/metadata/x509/"
        "svc%40example.iam.gserviceaccount.com, account svc%40example.iam.gserviceaccount.com"
    )

    safe_message = redact_credential_secrets(message, payload)

    assert safe_message == "certificate [redacted], account [redacted]"


def test_dataset_catalog_reads_the_catalog_once_per_process(monkeypatch):
    """Calls after the first one reuse the catalog instead of reading it again."""
    calls = []

    def fake_list_datasets(verbosity):
        calls.append(verbosity)
        return [{"name": "dem_copernicus_glo30", "display_name": "Copernicus DEM GLO-30"}]

    monkeypatch.setattr(helpers, "list_datasets", fake_list_datasets)
    dataset_catalog.cache_clear()
    try:
        first = dataset_catalog()
        second = dataset_catalog()
    finally:
        # Later tests read the real catalog.
        dataset_catalog.cache_clear()

    assert calls == ["full"]
    assert second is first
    assert first == {
        "dem_copernicus_glo30": {
            "name": "dem_copernicus_glo30",
            "display_name": "Copernicus DEM GLO-30",
        }
    }
