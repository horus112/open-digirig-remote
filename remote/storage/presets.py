"""Built-in categorized transceiver & Digi-Rig profile presets (`GET /api/profiles/presets`)."""

from __future__ import annotations

from pydantic import BaseModel

from remote.storage.profiles import (
    AudioProfileConfig,
    CatConfig,
    CosConfig,
    DeviceProfileCreate,
    ProfileCapabilities,
    PttConfig,
)


class ProfilePreset(BaseModel):
    """Named, categorized device template returned by `/api/profiles/presets`."""

    id: str
    category: str
    label: str
    description: str
    profile: DeviceProfileCreate


# ---------------------------------------------------------------------------
# German / IARU Region 1 Amateur Radio Band Limits
# ---------------------------------------------------------------------------

_DL_80M_10M_BANDS: list[tuple[int, int]] = [
    (3_500_000, 3_800_000),   # 80m
    (5_351_500, 5_366_500),   # 60m
    (7_000_000, 7_200_000),   # 40m
    (10_100_000, 10_150_000), # 30m
    (14_000_000, 14_350_000), # 20m
    (18_068_000, 18_168_000), # 17m
    (21_000_000, 21_450_000), # 15m
    (24_890_000, 24_990_000), # 12m
    (28_000_000, 29_700_000), # 10m
]

_DL_HF_10M_BANDS: list[tuple[int, int]] = [
    (1_810_000, 2_000_000),   # 160m
    *_DL_80M_10M_BANDS,
]

_DL_HF_6M_BANDS: list[tuple[int, int]] = [
    *_DL_HF_10M_BANDS,
    (50_000_000, 52_000_000), # 6m
]

_DL_IC7300_BANDS: list[tuple[int, int]] = [
    *_DL_HF_6M_BANDS,
    (70_000_000, 70_500_000), # 4m (EU/DL)
]

_DL_ALLBAND_VHF_UHF: list[tuple[int, int]] = [
    *_DL_HF_6M_BANDS,
    (144_000_000, 146_000_000), # 2m
    (430_000_000, 440_000_000), # 70cm
]

_DL_VHF_UHF_SHF_BANDS: list[tuple[int, int]] = [
    (144_000_000, 146_000_000),     # 2m
    (430_000_000, 440_000_000),     # 70cm
    (1_240_000_000, 1_300_000_000), # 23cm
]


_NO_CAT_CAPABILITIES = ProfileCapabilities(
    vfo_tune=False,
    band_limits=[],
    modes=["FM"],
    s_meter=False,
    ctcss=False,
    power_control=False,
    up_down_gpio=False,
    offset=False,
    bandwidth=False,
    volume_control=False,
    squelch_control=False,
    dual_vfo=False,
)


def _hf_caps(
    *,
    bands: list[tuple[int, int]],
    modes: list[str],
    atu: bool = True,
    rx_filter: bool = True,
    rf_power_slider: bool = True,
    preamp_att: bool = True,
    nb_nr: bool = True,
    split: bool = True,
    swr_meter: bool = True,
    rf_spectrum: bool = False,
    ctcss: bool = False,
    offset: bool = False,
) -> ProfileCapabilities:
    return ProfileCapabilities(
        vfo_tune=True,
        band_limits=list(bands),
        modes=list(modes),
        s_meter=True,
        ctcss=ctcss,
        power_control=rf_power_slider,
        up_down_gpio=False,
        offset=offset,
        bandwidth=False,
        volume_control=False,
        squelch_control=False,
        dual_vfo=True,
        atu=atu,
        rx_filter=rx_filter,
        rf_power_slider=rf_power_slider,
        preamp_att=preamp_att,
        nb_nr=nb_nr,
        split=split,
        swr_meter=swr_meter,
        rf_spectrum=rf_spectrum,
    )


def list_profile_presets() -> list[ProfilePreset]:
    """Return categorized starter templates for popular transceivers and Digi-Rig interfaces."""
    return [
        # =====================================================================
        # 1. Icom (CI-V & Hamlib)
        # =====================================================================
        ProfilePreset(
            id="icom_ic7300_civ",
            category="Icom (CI-V & Hamlib)",
            label="Icom IC-7300 (Direkt CI-V + HF-Wasserfall)",
            description="Nativer Icom CI-V Treiber (115200 Bd, 0x94) inkl. 475-Bin HF-Panadapter, ATU & Click-to-Tune",
            profile=DeviceProfileCreate(
                name="Icom IC-7300 (Direkt CI-V)",
                description="Icom IC-7300 direkt via USB-CI-V (115200 Bd, 0x94) mit echtem HF-Spektrum & Click-to-Tune",
                cat=CatConfig(
                    driver="icom_civ",
                    serial_port="/dev/ttyUSB0",
                    baudrate=115200,
                    civ_address=0x94,
                    scope_enabled=True,
                    timeout_s=1.0,
                ),
                ptt=PttConfig(driver="cat"),
                cos=CosConfig(driver="cat_poll"),
                audio=AudioProfileConfig(
                    channel_mode="mono",
                    sample_rate=48000,
                    rx_gain_db=0.0,
                    tx_gain_db=-3.0,
                    default_dsp_profile="voice",
                ),
                capabilities=_hf_caps(
                    bands=_DL_IC7300_BANDS,
                    modes=["USB", "LSB", "DATA-U", "DATA-L", "CW", "FM", "AM"],
                    atu=True,
                    rf_spectrum=True,
                ),
            ),
        ),
        ProfilePreset(
            id="icom_ic7300",
            category="Icom (CI-V & Hamlib)",
            label="Icom IC-7300 (USB / Hamlib 3073)",
            description="KW/6m/4m-Transceiver über Hamlib rigctld (CAT-PTT, ATU, S-Meter, Digimodes/SSB)",
            profile=DeviceProfileCreate(
                name="Icom IC-7300 (Hamlib)",
                description="Icom IC-7300 via USB-Audio & Hamlib rigctld (Modell 3073, 127.0.0.1:4532)",
                cat=CatConfig(
                    driver="hamlib",
                    rigctld_host="127.0.0.1",
                    rigctld_port=4532,
                    rig_model=3073,
                    baudrate=19200,
                    timeout_s=2.0,
                ),
                ptt=PttConfig(driver="cat"),
                cos=CosConfig(driver="cat_poll"),
                audio=AudioProfileConfig(
                    channel_mode="mono",
                    sample_rate=48000,
                    rx_gain_db=0.0,
                    tx_gain_db=-3.0,
                    default_dsp_profile="digimodes",
                ),
                capabilities=_hf_caps(
                    bands=_DL_IC7300_BANDS,
                    modes=["USB", "LSB", "DATA-U", "DATA-L", "CW", "FM", "AM"],
                    atu=True,
                    rf_spectrum=False,
                ),
            ),
        ),
        ProfilePreset(
            id="icom_ic705_civ",
            category="Icom (CI-V & Hamlib)",
            label="Icom IC-705 (Direkt CI-V 0xA4 + HF-Wasserfall)",
            description="Portabler Allmode-SDR (160m–70cm) direkt per CI-V inkl. HF-Panadapter & Click-to-Tune",
            profile=DeviceProfileCreate(
                name="Icom IC-705 (Direkt CI-V)",
                description="Icom IC-705 via USB-CI-V (115200 Bd, 0xA4, 160m–70cm) mit HF-Spektrum",
                cat=CatConfig(
                    driver="icom_civ",
                    serial_port="/dev/ttyACM0",
                    baudrate=115200,
                    civ_address=0xA4,
                    scope_enabled=True,
                    timeout_s=1.0,
                ),
                ptt=PttConfig(driver="cat"),
                cos=CosConfig(driver="cat_poll"),
                audio=AudioProfileConfig(
                    channel_mode="mono",
                    sample_rate=48000,
                    rx_gain_db=0.0,
                    tx_gain_db=-3.0,
                    default_dsp_profile="voice",
                ),
                capabilities=_hf_caps(
                    bands=_DL_ALLBAND_VHF_UHF,
                    modes=["USB", "LSB", "DATA-U", "DATA-L", "CW", "FM", "AM"],
                    atu=False,
                    rf_spectrum=True,
                    ctcss=True,
                    offset=True,
                ),
            ),
        ),
        ProfilePreset(
            id="icom_ic9700_civ",
            category="Icom (CI-V & Hamlib)",
            label="Icom IC-9700 (Direkt CI-V 0xA2 + Spektrum)",
            description="UKW/SHF Allmode-SDR (2m / 70cm / 23cm) direkt per CI-V inkl. Echtzeit-Panadapter",
            profile=DeviceProfileCreate(
                name="Icom IC-9700 (Direkt CI-V)",
                description="Icom IC-9700 via USB-CI-V (115200 Bd, 0xA2, 2m/70cm/23cm) mit Spektrum",
                cat=CatConfig(
                    driver="icom_civ",
                    serial_port="/dev/ttyUSB0",
                    baudrate=115200,
                    civ_address=0xA2,
                    scope_enabled=True,
                    timeout_s=1.0,
                ),
                ptt=PttConfig(driver="cat"),
                cos=CosConfig(driver="cat_poll"),
                audio=AudioProfileConfig(
                    channel_mode="mono",
                    sample_rate=48000,
                    rx_gain_db=0.0,
                    tx_gain_db=-3.0,
                    default_dsp_profile="voice",
                ),
                capabilities=_hf_caps(
                    bands=_DL_VHF_UHF_SHF_BANDS,
                    modes=["USB", "LSB", "DATA-U", "DATA-L", "CW", "FM", "AM"],
                    atu=False,
                    rf_spectrum=True,
                    ctcss=True,
                    offset=True,
                ),
            ),
        ),
        ProfilePreset(
            id="icom_ic7100",
            category="Icom (CI-V & Hamlib)",
            label="Icom IC-7100 (USB / Hamlib 3070)",
            description="Allband-Transceiver (160m–70cm) über Hamlib rigctld (CAT-PTT, S-Meter, CTCSS)",
            profile=DeviceProfileCreate(
                name="Icom IC-7100 (Hamlib)",
                description="Icom IC-7100 via USB-Audio & Hamlib rigctld (Modell 3070)",
                cat=CatConfig(
                    driver="hamlib",
                    rigctld_host="127.0.0.1",
                    rigctld_port=4532,
                    rig_model=3070,
                    baudrate=19200,
                    timeout_s=2.0,
                ),
                ptt=PttConfig(driver="cat"),
                cos=CosConfig(driver="cat_poll"),
                audio=AudioProfileConfig(
                    channel_mode="mono",
                    sample_rate=48000,
                    rx_gain_db=0.0,
                    tx_gain_db=-3.0,
                    default_dsp_profile="voice",
                ),
                capabilities=_hf_caps(
                    bands=_DL_ALLBAND_VHF_UHF,
                    modes=["USB", "LSB", "DATA-U", "DATA-L", "CW", "FM", "AM"],
                    atu=False,
                    rf_spectrum=False,
                    ctcss=True,
                    offset=True,
                ),
            ),
        ),
        # =====================================================================
        # 2. Yaesu
        # =====================================================================
        ProfilePreset(
            id="yaesu_ft991a",
            category="Yaesu",
            label="Yaesu FT-991A (USB / Hamlib 1035)",
            description="Allband/Allmode-Transceiver (160m–70cm) mit internem ATU, CTCSS & Direct-USB-Audio",
            profile=DeviceProfileCreate(
                name="Yaesu FT-991A (Hamlib)",
                description="Yaesu FT-991A via USB-Audio & Hamlib rigctld (Modell 1035, 38400 Bd)",
                cat=CatConfig(
                    driver="hamlib",
                    rigctld_host="127.0.0.1",
                    rigctld_port=4532,
                    rig_model=1035,
                    baudrate=38400,
                    timeout_s=2.0,
                ),
                ptt=PttConfig(driver="cat"),
                cos=CosConfig(driver="cat_poll"),
                audio=AudioProfileConfig(
                    channel_mode="mono",
                    sample_rate=48000,
                    rx_gain_db=0.0,
                    tx_gain_db=-3.0,
                    default_dsp_profile="voice",
                ),
                capabilities=_hf_caps(
                    bands=_DL_ALLBAND_VHF_UHF,
                    modes=["USB", "LSB", "FM", "AM", "CW", "DATA-USB", "DATA-LSB"],
                    atu=True,
                    ctcss=True,
                    offset=True,
                ),
            ),
        ),
        ProfilePreset(
            id="yaesu_ft710",
            category="Yaesu",
            label="Yaesu FT-710 (USB / Hamlib 1049)",
            description="Kompakter KW/6m-SDR mit internem ATU & eingebautem USB-Audio/CAT",
            profile=DeviceProfileCreate(
                name="Yaesu FT-710 (Hamlib)",
                description="Yaesu FT-710 AESS/Field via USB & Hamlib rigctld (Modell 1049)",
                cat=CatConfig(
                    driver="hamlib",
                    rigctld_host="127.0.0.1",
                    rigctld_port=4532,
                    rig_model=1049,
                    baudrate=38400,
                    timeout_s=2.0,
                ),
                ptt=PttConfig(driver="cat"),
                cos=CosConfig(driver="cat_poll"),
                audio=AudioProfileConfig(
                    channel_mode="mono",
                    sample_rate=48000,
                    rx_gain_db=0.0,
                    tx_gain_db=-3.0,
                    default_dsp_profile="voice",
                ),
                capabilities=_hf_caps(
                    bands=_DL_HF_6M_BANDS,
                    modes=["USB", "LSB", "CW", "FM", "AM", "DATA-USB", "DATA-LSB"],
                    atu=True,
                ),
            ),
        ),
        ProfilePreset(
            id="yaesu_ftdx10",
            category="Yaesu",
            label="Yaesu FTDX10 (USB / Hamlib 1042)",
            description="Hybrid-SDR KW/6m-Transceiver mit ATU, RX-Filter & NB/NR über Hamlib",
            profile=DeviceProfileCreate(
                name="Yaesu FTDX10 (Hamlib)",
                description="Yaesu FTDX10 via USB & Hamlib rigctld (Modell 1042)",
                cat=CatConfig(
                    driver="hamlib",
                    rigctld_host="127.0.0.1",
                    rigctld_port=4532,
                    rig_model=1042,
                    baudrate=38400,
                    timeout_s=2.0,
                ),
                ptt=PttConfig(driver="cat"),
                cos=CosConfig(driver="cat_poll"),
                audio=AudioProfileConfig(
                    channel_mode="mono",
                    sample_rate=48000,
                    rx_gain_db=0.0,
                    tx_gain_db=-3.0,
                    default_dsp_profile="voice",
                ),
                capabilities=_hf_caps(
                    bands=_DL_HF_6M_BANDS,
                    modes=["USB", "LSB", "CW", "FM", "AM", "DATA-USB", "DATA-LSB"],
                    atu=True,
                ),
            ),
        ),
        ProfilePreset(
            id="yaesu_ft891",
            category="Yaesu",
            label="Yaesu FT-891 (USB-CAT / Hamlib 1036)",
            description="Mobiler KW/6m-Transceiver (ohne internen ATU) mit CAT-PTT & RX-Filter",
            profile=DeviceProfileCreate(
                name="Yaesu FT-891 (Hamlib)",
                description="Yaesu FT-891 via USB-CAT & externem Audio-Interface (Modell 1036)",
                cat=CatConfig(
                    driver="hamlib",
                    rigctld_host="127.0.0.1",
                    rigctld_port=4532,
                    rig_model=1036,
                    baudrate=38400,
                    timeout_s=2.0,
                ),
                ptt=PttConfig(driver="cat"),
                cos=CosConfig(driver="cat_poll"),
                audio=AudioProfileConfig(
                    channel_mode="mono",
                    sample_rate=48000,
                    rx_gain_db=0.0,
                    tx_gain_db=-3.0,
                    default_dsp_profile="voice",
                ),
                capabilities=_hf_caps(
                    bands=_DL_HF_6M_BANDS,
                    modes=["USB", "LSB", "CW", "FM", "AM", "DATA-USB", "DATA-LSB"],
                    atu=False,
                ),
            ),
        ),
        ProfilePreset(
            id="yaesu_ft817_818",
            category="Yaesu",
            label="Yaesu FT-817 / FT-818 (Hamlib 1020)",
            description="Klassischer QRP-Allband-Transceiver (160m–70cm, CAT-PTT oder Digirig RTS)",
            profile=DeviceProfileCreate(
                name="Yaesu FT-817 / FT-818 (Hamlib)",
                description="Yaesu FT-817/FT-818 via CAT (Modell 1020, 9600 Bd) & Audio-Interface",
                cat=CatConfig(
                    driver="hamlib",
                    rigctld_host="127.0.0.1",
                    rigctld_port=4532,
                    rig_model=1020,
                    baudrate=9600,
                    timeout_s=2.0,
                ),
                ptt=PttConfig(driver="cat"),
                cos=CosConfig(driver="cat_poll"),
                audio=AudioProfileConfig(
                    channel_mode="mono",
                    sample_rate=48000,
                    rx_gain_db=0.0,
                    tx_gain_db=-3.0,
                    default_dsp_profile="voice",
                ),
                capabilities=_hf_caps(
                    bands=_DL_ALLBAND_VHF_UHF,
                    modes=["USB", "LSB", "CW", "FM", "AM", "PKTUSB"],
                    atu=False,
                    rx_filter=False,
                    preamp_att=False,
                    nb_nr=False,
                    ctcss=True,
                    offset=True,
                ),
            ),
        ),
        # =====================================================================
        # 3. Xiegu
        # =====================================================================
        ProfilePreset(
            id="xiegu_g90",
            category="Xiegu",
            label="Xiegu G90 (Hamlib 3088)",
            description="20-W-KW-Transceiver (160m–10m) mit starkem internem ATU & CI-V/Hamlib",
            profile=DeviceProfileCreate(
                name="Xiegu G90 (Hamlib)",
                description="Xiegu G90 (160m–10m, ATU) via Hamlib rigctld (Modell 3088, 19200 Bd)",
                cat=CatConfig(
                    driver="hamlib",
                    rigctld_host="127.0.0.1",
                    rigctld_port=4532,
                    rig_model=3088,
                    baudrate=19200,
                    timeout_s=2.0,
                ),
                ptt=PttConfig(driver="cat"),
                cos=CosConfig(driver="cat_poll"),
                audio=AudioProfileConfig(
                    channel_mode="mono",
                    sample_rate=48000,
                    rx_gain_db=0.0,
                    tx_gain_db=-3.0,
                    default_dsp_profile="voice",
                ),
                capabilities=_hf_caps(
                    bands=_DL_HF_10M_BANDS,
                    modes=["USB", "LSB", "CW", "AM", "FM"],
                    atu=True,
                ),
            ),
        ),
        ProfilePreset(
            id="xiegu_x6100",
            category="Xiegu",
            label="Xiegu X6100 (USB / Hamlib 3087)",
            description="Portabler KW/6m-QRP-SDR mit internem ATU & USB-Audio/CAT",
            profile=DeviceProfileCreate(
                name="Xiegu X6100 (Hamlib)",
                description="Xiegu X6100 (160m–6m, ATU) via USB & Hamlib rigctld (Modell 3087)",
                cat=CatConfig(
                    driver="hamlib",
                    rigctld_host="127.0.0.1",
                    rigctld_port=4532,
                    rig_model=3087,
                    baudrate=19200,
                    timeout_s=2.0,
                ),
                ptt=PttConfig(driver="cat"),
                cos=CosConfig(driver="cat_poll"),
                audio=AudioProfileConfig(
                    channel_mode="mono",
                    sample_rate=48000,
                    rx_gain_db=0.0,
                    tx_gain_db=-3.0,
                    default_dsp_profile="voice",
                ),
                capabilities=_hf_caps(
                    bands=_DL_HF_6M_BANDS,
                    modes=["USB", "LSB", "CW", "AM", "FM", "DATA-U", "DATA-L"],
                    atu=True,
                ),
            ),
        ),
        # =====================================================================
        # 4. Kenwood
        # =====================================================================
        ProfilePreset(
            id="kenwood_ts590",
            category="Kenwood",
            label="Kenwood TS-590S / SG (USB / Hamlib 2037)",
            description="Bewährter KW/6m-Transceiver mit ATU, RX-Filter & eingebautem USB-Audio",
            profile=DeviceProfileCreate(
                name="Kenwood TS-590S / SG (Hamlib)",
                description="Kenwood TS-590S/SG via USB-Audio & Hamlib rigctld (Modell 2037, 115200 Bd)",
                cat=CatConfig(
                    driver="hamlib",
                    rigctld_host="127.0.0.1",
                    rigctld_port=4532,
                    rig_model=2037,
                    baudrate=115200,
                    timeout_s=2.0,
                ),
                ptt=PttConfig(driver="cat"),
                cos=CosConfig(driver="cat_poll"),
                audio=AudioProfileConfig(
                    channel_mode="mono",
                    sample_rate=48000,
                    rx_gain_db=0.0,
                    tx_gain_db=-3.0,
                    default_dsp_profile="voice",
                ),
                capabilities=_hf_caps(
                    bands=_DL_HF_6M_BANDS,
                    modes=["USB", "LSB", "CW", "FM", "AM", "DATA-USB", "DATA-LSB"],
                    atu=True,
                ),
            ),
        ),
        ProfilePreset(
            id="kenwood_ts890",
            category="Kenwood",
            label="Kenwood TS-890S (USB / Hamlib 2041)",
            description="High-End KW/6m-Transceiver mit ATU, RX-Filter, Preamp/ATT & NB/NR",
            profile=DeviceProfileCreate(
                name="Kenwood TS-890S (Hamlib)",
                description="Kenwood TS-890S via USB-Audio & Hamlib rigctld (Modell 2041, 115200 Bd)",
                cat=CatConfig(
                    driver="hamlib",
                    rigctld_host="127.0.0.1",
                    rigctld_port=4532,
                    rig_model=2041,
                    baudrate=115200,
                    timeout_s=2.0,
                ),
                ptt=PttConfig(driver="cat"),
                cos=CosConfig(driver="cat_poll"),
                audio=AudioProfileConfig(
                    channel_mode="mono",
                    sample_rate=48000,
                    rx_gain_db=0.0,
                    tx_gain_db=-3.0,
                    default_dsp_profile="voice",
                ),
                capabilities=_hf_caps(
                    bands=_DL_HF_6M_BANDS,
                    modes=["USB", "LSB", "CW", "FM", "AM", "DATA-USB", "DATA-LSB"],
                    atu=True,
                ),
            ),
        ),
        # =====================================================================
        # 5. QRP / Digimodes
        # =====================================================================
        ProfilePreset(
            id="qrplabs_qdx_qmx",
            category="QRP / Digimodes",
            label="QRP Labs QDX / QMX (USB / Hamlib 2014)",
            description="Ultrakompakter 5-W-Digimode/CW-Transceiver (80m–10m, USB/CW, DSP-Bypass Digimodes)",
            profile=DeviceProfileCreate(
                name="QRP Labs QDX / QMX (Hamlib)",
                description="QRP Labs QDX/QMX via USB-Audio & Hamlib (TS-440/480 Modell 2014, Digimodes)",
                cat=CatConfig(
                    driver="hamlib",
                    rigctld_host="127.0.0.1",
                    rigctld_port=4532,
                    rig_model=2014,
                    baudrate=38400,
                    timeout_s=2.0,
                ),
                ptt=PttConfig(driver="cat"),
                cos=CosConfig(driver="audio_level", audio_threshold_dbfs=-45.0),
                audio=AudioProfileConfig(
                    channel_mode="mono",
                    sample_rate=48000,
                    rx_gain_db=0.0,
                    tx_gain_db=-3.0,
                    default_dsp_profile="digimodes",
                ),
                capabilities=_hf_caps(
                    bands=_DL_80M_10M_BANDS,
                    modes=["USB", "CW"],
                    atu=False,
                    rx_filter=False,
                    rf_power_slider=False,
                    preamp_att=False,
                    nb_nr=False,
                    split=True,
                    swr_meter=False,
                ),
            ),
        ),
        ProfilePreset(
            id="elecraft_kx2_kx3",
            category="QRP / Digimodes",
            label="Elecraft KX2 / KX3 (Hamlib 2029)",
            description="Portabler QRP-Spitzentransceiver (160m–6m) mit ATU, RX-Filter & Preamp/NB/NR",
            profile=DeviceProfileCreate(
                name="Elecraft KX2 / KX3 (Hamlib)",
                description="Elecraft KX2/KX3 via Serial-CAT & Hamlib rigctld (Modell 2029, 38400 Bd)",
                cat=CatConfig(
                    driver="hamlib",
                    rigctld_host="127.0.0.1",
                    rigctld_port=4532,
                    rig_model=2029,
                    baudrate=38400,
                    timeout_s=2.0,
                ),
                ptt=PttConfig(driver="cat"),
                cos=CosConfig(driver="cat_poll"),
                audio=AudioProfileConfig(
                    channel_mode="mono",
                    sample_rate=48000,
                    rx_gain_db=0.0,
                    tx_gain_db=-3.0,
                    default_dsp_profile="voice",
                ),
                capabilities=_hf_caps(
                    bands=_DL_HF_6M_BANDS,
                    modes=["USB", "LSB", "CW", "AM", "FM", "DATA-U", "DATA-L"],
                    atu=True,
                ),
            ),
        ),
        # =====================================================================
        # 6. Interfaces & UKW
        # =====================================================================
        ProfilePreset(
            id="rt95_micbus",
            category="Interfaces & UKW",
            label="Retevis RT95 / AT-778UV (Mic-Bus)",
            description="1-Kabel-RJ45-Lösung: Mic-Bus CAT, Optokoppler GPIO-PTT & UP/DOWN, Sprach-DSP",
            profile=DeviceProfileCreate(
                name="Retevis RT95 / AT-778UV",
                description="1-Kabel-RJ45-Lösung (Mic-Bus CAT + Optokoppler GPIO + USB-Soundkarte)",
                cat=CatConfig(
                    driver="rt95_micbus",
                    serial_port="/dev/ttyUSB0",
                    timeout_s=0.6,
                    retries=4,
                    write_interval_s=0.5,
                ),
                ptt=PttConfig(
                    driver="rpi_gpio",
                    gpio_chip="/dev/gpiochip0",
                    gpio_ptt_pin=17,
                    gpio_up_pin=27,
                    gpio_down_pin=22,
                    gpio_pulse_ms=120,
                ),
                cos=CosConfig(driver="cat_poll"),
                audio=AudioProfileConfig(
                    channel_mode="mono",
                    sample_rate=48000,
                    rx_gain_db=0.0,
                    tx_gain_db=0.0,
                    default_dsp_profile="voice",
                ),
                capabilities=ProfileCapabilities(
                    vfo_tune=True,
                    band_limits=[(136_000_000, 174_000_000), (400_000_000, 490_000_000)],
                    modes=["FM", "NFM"],
                    s_meter=False,
                    ctcss=True,
                    power_control=True,
                    up_down_gpio=True,
                    offset=True,
                    bandwidth=True,
                    volume_control=True,
                    squelch_control=True,
                    dual_vfo=True,
                ),
            ),
        ),
        ProfilePreset(
            id="digirig_mobile",
            category="Interfaces & UKW",
            label="Digirig Mobile (Universal)",
            description="Digirig Mobile USB-Interface mit Hamlib CAT, RTS-PTT & Audio-Squelch",
            profile=DeviceProfileCreate(
                name="Digirig Mobile (Universal)",
                description="Digirig Mobile: Hamlib CAT + USB-Serial RTS PTT + Audio-Squelch",
                cat=CatConfig(
                    driver="hamlib",
                    rigctld_host="127.0.0.1",
                    rigctld_port=4532,
                    baudrate=9600,
                    timeout_s=2.0,
                ),
                ptt=PttConfig(
                    driver="serial_rts",
                    serial_port="",
                    invert=False,
                ),
                cos=CosConfig(
                    driver="audio_level",
                    audio_threshold_dbfs=-40.0,
                ),
                audio=AudioProfileConfig(
                    channel_mode="mono",
                    sample_rate=48000,
                    rx_gain_db=0.0,
                    tx_gain_db=-3.0,
                    default_dsp_profile="digimodes",
                ),
                capabilities=ProfileCapabilities(
                    vfo_tune=True,
                    band_limits=list(_DL_ALLBAND_VHF_UHF),
                    modes=["USB", "LSB", "FM", "NFM", "PKTUSB"],
                    s_meter=True,
                    ctcss=False,
                    power_control=True,
                    up_down_gpio=False,
                    offset=False,
                    bandwidth=False,
                    volume_control=False,
                    squelch_control=False,
                    dual_vfo=True,
                ),
            ),
        ),
        ProfilePreset(
            id="direct_usb_yaesu_kenwood",
            category="Interfaces & UKW",
            label="Direct-USB Transceiver – Yaesu / Kenwood (Universal)",
            description="Generische Direct-USB-Vorlage für Yaesu/Kenwood via Hamlib CAT & CAT-PTT",
            profile=DeviceProfileCreate(
                name="Yaesu / Kenwood Direct-USB (Hamlib)",
                description="Direct-USB Transceiver (z. B. FT-991A / TS-590) via Hamlib rigctld",
                cat=CatConfig(
                    driver="hamlib",
                    rigctld_host="127.0.0.1",
                    rigctld_port=4532,
                    baudrate=38400,
                    timeout_s=2.0,
                ),
                ptt=PttConfig(driver="cat"),
                cos=CosConfig(driver="cat_poll"),
                audio=AudioProfileConfig(
                    channel_mode="mono",
                    sample_rate=48000,
                    rx_gain_db=0.0,
                    tx_gain_db=-3.0,
                    default_dsp_profile="digimodes",
                ),
                capabilities=_hf_caps(
                    bands=_DL_ALLBAND_VHF_UHF,
                    modes=["USB", "LSB", "FM", "AM", "CW", "DATA-USB", "DATA-LSB"],
                    atu=True,
                    ctcss=True,
                    offset=True,
                ),
            ),
        ),
        ProfilePreset(
            id="signalink_vox",
            category="Interfaces & UKW",
            label="SignaLink USB / VOX-Interface",
            description="Audio-getriggerte Hardware-VOX (keine PTT-Leitung), Software-Squelch & Digimodes",
            profile=DeviceProfileCreate(
                name="SignaLink USB / VOX",
                description="SignaLink USB / VOX-Interface (ohne CAT, PTT via TX-Audio-VOX)",
                cat=CatConfig(driver="none"),
                ptt=PttConfig(driver="vox"),
                cos=CosConfig(
                    driver="audio_level",
                    audio_threshold_dbfs=-40.0,
                ),
                audio=AudioProfileConfig(
                    channel_mode="mono",
                    sample_rate=48000,
                    rx_gain_db=0.0,
                    tx_gain_db=-3.0,
                    default_dsp_profile="digimodes",
                ),
                capabilities=_NO_CAT_CAPABILITIES.model_copy(),
            ),
        ),
        ProfilePreset(
            id="aioc_cm108",
            category="Interfaces & UKW",
            label="AIOC / CM108 USB-Interface",
            description="All-in-One-Cable / CM108-Soundkarte mit HID-GPIO3-PTT (ohne CAT)",
            profile=DeviceProfileCreate(
                name="AIOC / CM108 USB-Interface",
                description="AIOC / CM108 USB-Audio + HID GPIO3 PTT + Audio-Squelch (ohne CAT)",
                cat=CatConfig(driver="none"),
                ptt=PttConfig(
                    driver="cm108_hid",
                    hid_vid=0x0D8C,
                    hid_pid=0x000C,
                    cm108_gpio_pin=3,
                    invert=False,
                ),
                cos=CosConfig(
                    driver="audio_level",
                    audio_threshold_dbfs=-40.0,
                ),
                audio=AudioProfileConfig(
                    channel_mode="mono",
                    sample_rate=48000,
                    rx_gain_db=0.0,
                    tx_gain_db=-3.0,
                    default_dsp_profile="digimodes",
                ),
                capabilities=_NO_CAT_CAPABILITIES.model_copy(),
            ),
        ),
        ProfilePreset(
            id="handheld_no_cat",
            category="Interfaces & UKW",
            label="Handfunkgerät ohne CAT (Audio + GPIO/Serial-PTT)",
            description="Universelles Handfunkgerät (z. B. UV-5R / FT-65) mit GPIO-PTT & Sprach-DSP",
            profile=DeviceProfileCreate(
                name="Handfunkgerät (Audio + PTT)",
                description="Audio + GPIO/Serial-PTT ohne CAT-Steuerung",
                cat=CatConfig(driver="none"),
                ptt=PttConfig(
                    driver="rpi_gpio",
                    gpio_chip="/dev/gpiochip0",
                    gpio_ptt_pin=17,
                    gpio_up_pin=27,
                    gpio_down_pin=22,
                    gpio_pulse_ms=120,
                ),
                cos=CosConfig(
                    driver="audio_level",
                    audio_threshold_dbfs=-40.0,
                ),
                audio=AudioProfileConfig(
                    channel_mode="mono",
                    sample_rate=48000,
                    rx_gain_db=0.0,
                    tx_gain_db=0.0,
                    default_dsp_profile="voice",
                ),
                capabilities=_NO_CAT_CAPABILITIES.model_copy(),
            ),
        ),
    ]
