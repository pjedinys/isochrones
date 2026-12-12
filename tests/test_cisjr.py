"""Převod CIS JŘ -> GTFS na malých syntetických vstupech (bez sítě)."""
import csv
import datetime as dt
import gzip
import io
import zipfile

from izochrony import cisjr
from izochrony.cisjr import CoordIndex, Sources, Window

D = dt.date


# ------------------------------------------------------------------ generátory vstupů
def _bits(from_date: dt.date, days: list[dt.date], length: int = 40) -> str:
    return "".join("1" if from_date + dt.timedelta(days=i) in days else "0" for i in range(length))


def netex_jdf(public, vfrom, vto, journeys, detour=False, mode="bus", short=None, linext=None):
    """journeys: [(bits_from, bits, [(název, příjezd, odjezd, ForBoarding, ForAlighting, RequestStop)])]"""
    cal, ssp, pat, sj = [], [], [], []
    names = {}
    for j, (bf, bits, stops) in enumerate(journeys, 1):
        cal.append(f'<UicOperatingPeriod id="CZ:x:UicOperatingPeriod:{j}"><FromDate>{bf}T00:00:00</FromDate>'
                   f'<ToDate>{vto}T00:00:00</ToDate><ValidDayBits>{bits}</ValidDayBits></UicOperatingPeriod>')
        pts, times = [], []
        for k, (name, a, d, fb, fa, rq) in enumerate(stops, 1):
            sid = names.setdefault(name, len(names) + 1)
            flags = "".join(f"<{t}>{v}</{t}>" for t, v in (("ForBoarding", fb), ("ForAlighting", fa), ("RequestStop", rq)) if v)
            pts.append(f'<StopPointInJourneyPattern id="CZ:x:SPIJP:{j}_{k}" order="{k}">'
                       f'<ScheduledStopPointRef ref="CZ:x:ScheduledStopPoint:{sid}"/>{flags}</StopPointInJourneyPattern>')
            tt = (f"<ArrivalTime>{a}</ArrivalTime>" if a else "") + (f"<DepartureTime>{d}</DepartureTime>" if d else "")
            times.append(f'<TimetabledPassingTime><StopPointInJourneyPatternRef ref="CZ:x:SPIJP:{j}_{k}"/>{tt}</TimetabledPassingTime>')
        pat.append(f'<ServiceJourneyPattern id="CZ:x:SJP:{j}"><pointsInSequence>{"".join(pts)}</pointsInSequence></ServiceJourneyPattern>')
        sj.append(f'<ServiceJourney id="CZ:x:ServiceJourney:{public}_{j}"><Name>{j}</Name><TransportMode>{mode}</TransportMode>'
                  f'<dayTypes><DayTypeRef ref="CZ:x:DayType:{j}"/></dayTypes>'
                  f'<ServiceJourneyPatternRef ref="CZ:x:SJP:{j}"/><passingTimes>{"".join(times)}</passingTimes></ServiceJourney>')
    for n, i in names.items():
        ssp.append(f'<ScheduledStopPoint id="CZ:x:ScheduledStopPoint:{i}"><Name>{n}</Name><Location/></ScheduledStopPoint>')
    dta = "".join(f'<DayTypeAssignment><OperatingPeriodRef ref="CZ:x:UicOperatingPeriod:{j}"/>'
                  f'<DayTypeRef ref="CZ:x:DayType:{j}"/><isAvailable>true</isAvailable></DayTypeAssignment>'
                  for j in range(1, len(journeys) + 1))
    kv = f"<KeyValue><Key>JdfDetourTimetable</Key><Value>{int(detour)}</Value></KeyValue>"
    if linext:
        kv += f"<KeyValue><Key>JdfLinExt</Key><Value>{linext}</Value></KeyValue>"
    return f"""<?xml version="1.0" encoding="utf-8"?>
<PublicationDelivery xmlns="http://www.netex.org.uk/netex"><PublicationTimestamp>2026-12-09T19:00:01</PublicationTimestamp>
<dataObjects><CompositeFrame><frames>
<ResourceFrame><organisations><Operator id="CZ:x:Operator:12345678_1"><PublicCode>12345678</PublicCode>
<LegalName>Dopravce a.s.</LegalName></Operator></organisations></ResourceFrame>
<ServiceCalendarFrame><ServiceCalendar><operatingPeriods>{"".join(cal)}</operatingPeriods>
<dayTypeAssignments>{dta}</dayTypeAssignments></ServiceCalendar></ServiceCalendarFrame>
<ServiceFrame><lines><Line id="CZ:x:Line:{public}_1"><ValidBetween><FromDate>{vfrom}T00:00:00</FromDate>
<ToDate>{vto}T00:00:00</ToDate></ValidBetween><keyList>{kv}</keyList><Name>Linka {public}</Name>
<ShortName>{short or public}</ShortName><TransportMode>{mode}</TransportMode><PublicCode>{public}</PublicCode>
<OperatorRef ref="CZ:x:Operator:12345678_1"/></Line></lines>
<scheduledStopPoints>{"".join(ssp)}</scheduledStopPoints><journeyPatterns>{"".join(pat)}</journeyPatterns></ServiceFrame>
<TimetableFrame><vehicleJourneys>{"".join(sj)}</vehicleJourneys></TimetableFrame>
</frames></CompositeFrame></dataObjects></PublicationDelivery>"""


def netex_rail(pa, bits_from, bits, stops, otn="4370", related=None, orig=None, pubts="2026-12-07T12:00:00"):
    """stops: [(kód, název, příjezd, offset, odjezd, offset, StopUse|None)] - orig = (od, bitmapa)"""
    ssp, pts, times = [], [], []
    for k, (code, name, a, ao, d, do, use) in enumerate(stops, 1):
        ssp.append(f'<ScheduledStopPoint id="CZ:CISJR_CZPTT:ScheduledStopPoint:{code}"><Name>{name}</Name><Location/></ScheduledStopPoint>')
        u = f"<StopUse>{use}</StopUse>" if use else ""
        pts.append(f'<StopPointInJourneyPattern id="P{k}" order="{k}"><ScheduledStopPointRef ref="CZ:CISJR_CZPTT:ScheduledStopPoint:{code}"/>{u}'
                   f'<noticeAssignments><NoticeAssignment><keyList><KeyValue><Key>TrainType</Key><Value>1</Value></KeyValue>'
                   f'<KeyValue><Key>TrafficType</Key><Value>11</Value></KeyValue>'
                   f'<KeyValue><Key>CommercialTrafficType</Key><Value>84</Value></KeyValue>'
                   f'<KeyValue><Key>OperationalTrainNumber</Key><Value>{otn}</Value></KeyValue></keyList></NoticeAssignment>'
                   f'</noticeAssignments></StopPointInJourneyPattern>')
        tt = ""
        if a:
            tt += f"<ArrivalTime>{a}</ArrivalTime><ArrivalDayOffset>{ao}</ArrivalDayOffset>"
        if d:
            tt += f"<DepartureTime>{d}</DepartureTime><DepartureDayOffset>{do}</DepartureDayOffset>"
        times.append(f'<TimetabledPassingTime><StopPointInJourneyPatternRef ref="P{k}"/>{tt}</TimetabledPassingTime>')
    kv = f"<KeyValue><Key>PlannedTransportIdentifiers</Key><Value>{pa}</Value></KeyValue>"
    if related:
        kv += (f"<KeyValue><Key>RelatedPlannedTransportIdentifiers</Key><Value>{related}</Value></KeyValue>"
               f"<KeyValue><Key>CZReroute</Key><Value>1</Value></KeyValue>"
               f"<KeyValue><Key>CZOriginalCalendarBitmap</Key><Value>{orig[1]}</Value></KeyValue>"
               f"<KeyValue><Key>CZOriginalCalendarStartDate</Key><Value>{orig[0]}T00:00:00</Value></KeyValue>")
    return f"""<?xml version="1.0" encoding="utf-8"?>
<PublicationDelivery xmlns="http://www.netex.org.uk/netex"><PublicationTimestamp>{pubts}</PublicationTimestamp>
<dataObjects><CompositeFrame><frames>
<ResourceFrame><organisations><Operator id="CZ:CISJR_CZPTT:Operator:1154"><PublicCode>1154</PublicCode>
<LegalName>České dráhy, a.s.</LegalName></Operator></organisations></ResourceFrame>
<ServiceCalendarFrame><ServiceCalendar><operatingPeriods><UicOperatingPeriod id="U1"><FromDate>{bits_from}T00:00:00</FromDate>
<ToDate>2027-12-11T00:00:00</ToDate><ValidDayBits>{bits}</ValidDayBits></UicOperatingPeriod></operatingPeriods>
<dayTypeAssignments><DayTypeAssignment><OperatingPeriodRef ref="U1"/><DayTypeRef ref="DT1"/></DayTypeAssignment></dayTypeAssignments>
</ServiceCalendar></ServiceCalendarFrame>
<ServiceFrame><lines><Line id="CZ:CISJR_CZPTT:Line:{otn}"><Name>{otn}</Name><TransportMode>rail</TransportMode>
<PublicCode>{otn}</PublicCode><OperatorRef ref="CZ:CISJR_CZPTT:Operator:1154"/></Line></lines>
<scheduledStopPoints>{"".join(ssp)}</scheduledStopPoints>
<journeyPatterns><ServiceJourneyPattern id="SJP1"><pointsInSequence>{"".join(pts)}</pointsInSequence></ServiceJourneyPattern></journeyPatterns>
</ServiceFrame>
<TimetableFrame><vehicleJourneys><ServiceJourney id="CZ:CISJR_CZPTT:ServiceJourney:{pa}"><keyList>{kv}</keyList>
<TransportMode>rail</TransportMode><dayTypes><DayTypeRef ref="DT1"/></dayTypes><OperatorRef ref="CZ:CISJR_CZPTT:Operator:1154"/>
<passingTimes>{"".join(times)}</passingTimes></ServiceJourney></vehicleJourneys></TimetableFrame>
</frames></CompositeFrame></dataObjects></PublicationDelivery>"""


def _ids(core, obj="PA", company="0054", variant="00"):
    return (f"<ObjectType>{obj}</ObjectType><Company>{company}</Company><Core>{core}</Core>"
            f"<Variant>{variant}</Variant><TimetableYear>2027</TimetableYear>")


def czptt(core, start, bits, locs, otn="1342", created="2026-11-14T14:27:18"):
    """locs: [(kód5, název, [(ALA|ALD, čas, offset)], {úkony}, TrafficType)]"""
    xl = []
    for code, name, timings, acts, traffic in locs:
        tm = "".join(f'<Timing TimingQualifierCode="{q}"><Time>{t}.0000000+01:00</Time><Offset>{o}</Offset></Timing>'
                     for q, t, o in timings)
        ac = "".join(f"<TrainActivity><TrainActivityType>{a}</TrainActivityType></TrainActivity>" for a in sorted(acts))
        xl.append(f"<CZPTTLocation><Location><CountryCodeISO>CZ</CountryCodeISO><LocationPrimaryCode>{code}</LocationPrimaryCode>"
                  f"<PrimaryLocationName>{name}</PrimaryLocationName></Location><TimingAtLocation>{tm}</TimingAtLocation>"
                  f"<ResponsibleRU>3288</ResponsibleRU><TrainType>1</TrainType><TrafficType>{traffic}</TrafficType>"
                  f"<CommercialTrafficType>122</CommercialTrafficType>{ac}<OperationalTrainNumber>{otn}</OperationalTrainNumber></CZPTTLocation>")
    return (f'<?xml version="1.0"?><CZPTTCISMessage><Identifiers><PlannedTransportIdentifiers>{_ids(core)}'
            f'</PlannedTransportIdentifiers><PlannedTransportIdentifiers>{_ids(core, "TR", "3288")}</PlannedTransportIdentifiers>'
            f'</Identifiers><CZPTTCreation>{created}</CZPTTCreation><CZPTTInformation>{"".join(xl)}'
            f'<PlannedCalendar><BitmapDays>{bits}</BitmapDays><ValidityPeriod><StartDateTime>{start}T00:00:00</StartDateTime>'
            f'<EndDateTime>2027-12-10T00:00:00</EndDateTime></ValidityPeriod></PlannedCalendar></CZPTTInformation></CZPTTCISMessage>')


def czptt_cancel(core, start, bits, ts="2026-12-10T10:00:00"):
    return (f'<?xml version="1.0"?><CZCanceledPTTMessage><PlannedTransportIdentifiers>{_ids(core)}</PlannedTransportIdentifiers>'
            f'<CZPTTCancelation>{ts}</CZPTTCancelation><PlannedCalendar><BitmapDays>{bits}</BitmapDays>'
            f'<ValidityPeriod><StartDateTime>{start}T00:00:00</StartDateTime><EndDateTime>{start}T00:00:00</EndDateTime>'
            f'</ValidityPeriod></PlannedCalendar></CZCanceledPTTMessage>')


# ------------------------------------------------------------------ pomocné
WIN = Window(D(2026, 12, 10), 8)          # --start 2026-12-11 --days 7: GTFS dny 10.-17. 12.


def _coords(names=(), codes=()):
    ci = CoordIndex()
    ci.add_layer("test", [(n, 50.0 + i * 0.01, 14.0 + i * 0.01) for i, n in enumerate(names)])
    ci.add_rail("test", [(c, 49.0 + i * 0.01, 16.0 + i * 0.01) for i, c in enumerate(codes)], [])
    return ci


def _zip(path, files: dict):
    with zipfile.ZipFile(path, "w") as z:
        for n, s in files.items():
            z.writestr(n, s)
    return path


def _read(zpath):
    out = {}
    with zipfile.ZipFile(zpath) as z:
        for n in z.namelist():
            out[n] = list(csv.DictReader(io.TextIOWrapper(z.open(n), "utf-8")))
    return out


def _dates(g, trip):
    sid = next(t["service_id"] for t in g["trips.txt"] if t["trip_id"] == trip)
    return sorted(r["date"] for r in g["calendar_dates.txt"] if r["service_id"] == sid)


def _times(g, trip):
    return [(r["arrival_time"], r["departure_time"], r["pickup_type"], r["drop_off_type"])
            for r in g["stop_times.txt"] if r["trip_id"] == trip]


# ------------------------------------------------------------------ testy
def test_window_mask_and_gvd():
    w = Window(D(2026, 12, 10), 3)        # e0 = 8. 12., 7 dní rozšířeného okna
    assert w.mask(D(2026, 12, 8), "1010000") == 0b101
    assert w.mask(D(2026, 12, 9), "11") == 0b110            # bitmapa začíná uvnitř okna
    assert w.mask(D(2026, 12, 1), "0" * 7 + "1" + "0" * 5 + "1") == 0b1 | 1 << 6
    assert w.mask(D(2027, 1, 1), "1111") == 0
    assert cisjr.gvd_period(2027) == (D(2026, 12, 13), D(2027, 12, 11))
    assert cisjr.gvd_period(2026) == (D(2025, 12, 14), D(2026, 12, 12))
    assert cisjr.gvd_years(Window(D(2026, 12, 10), 22)) == [2026, 2027]
    assert cisjr.pa_from_name("NX-PI-01_CZ_CISJR-CZPTT_Train-PA-0054---KADR062126-01-2027_20261207.xml") == \
        "PA/0054/--KADR062126/01/2027/"
    assert cisjr.pa_from_name("cancel_PA_0054_KT-----1105A_00_2027_20261219.xml.zip") == "PA/0054/KT-----1105A/00/2027/"
    assert cisjr.name_key("Nový Jičín,,aut.nádr.") == cisjr.name_key("nový  jičín, aut.nádr.")


def test_bus_midnight_calendar_and_flags(tmp_path):
    days = [D(2026, 12, 10), D(2026, 12, 12), D(2026, 12, 14), D(2026, 12, 20)]
    late = [("Obec,,A", None, "23:50:00", None, None, None), ("Obec,,B", "00:20:00", "00:21:00", "false", None, "true"),
            ("Obec,Část,C", "00:45:00", None, None, None, None)]
    early = [("Obec,,A", None, "08:00:00", None, None, None), ("Obec,Část,C", "08:30:00", None, None, None, None)]
    xml = netex_jdf("123456", "2026-01-01", "2027-12-31",
                    [("2026-12-01", _bits(D(2026, 12, 1), days), late), ("2026-12-01", _bits(D(2026, 12, 1), days), early)],
                    linext="30001;123")
    src = Sources(bus=[_zip(tmp_path / "bus.zip", {"NX-PI-01_CZ_CISJR-JDF_LINE-1_20261209.xml": xml})])
    out = tmp_path / "g.zip"
    st = cisjr.build(out, WIN, src, _coords(["Obec,A", "Obec,B", "Obec,Část,C"]))
    g = _read(out)
    assert st["trips"] == 2
    assert _times(g, "b1") == [("23:50:00", "23:50:00", "0", "0"), ("24:20:00", "24:21:00", "1", "3"),
                               ("24:45:00", "24:45:00", "0", "0")]
    # spoj přes půlnoc jede i 10. 12. (den před --start), ranní spoj ten den ne - 20. 12. je mimo okno
    assert _dates(g, "b1") == ["20261210", "20261212", "20261214"]
    assert _dates(g, "b2") == ["20261212", "20261214"]
    r = g["routes.txt"][0]
    assert (r["route_type"], r["cis_licence"], r["cis_ids"], r["cis_source"]) == ("3", "123456", "30001", "bus")
    assert {s["stop_name"] for s in g["stops.txt"]} == {"Obec,A", "Obec,B", "Obec,Část,C"}
    assert g["feed_info.txt"][0]["feed_start_date"] == "20261211"
    assert g["feed_info.txt"][0]["feed_end_date"] == "20261217"
    assert g["calendar.txt"] == [] and g["transfers.txt"] == []


def test_line_versions_latest_valid_from_wins(tmp_path):
    every = [D(2026, 12, 1) + dt.timedelta(days=i) for i in range(30)]
    stops_old = [("X,,1", None, "07:00:00", None, None, None), ("X,,2", "07:10:00", None, None, None, None)]
    stops_new = [("X,,1", None, "07:05:00", None, None, None), ("X,,2", "07:15:00", None, None, None, None)]
    stops_vyl = [("X,,1", None, "07:30:00", None, None, None), ("X,,2", "07:45:00", None, None, None, None)]
    jo = [("2026-12-01", _bits(D(2026, 12, 1), every), stops_old)]
    jn = [("2026-12-01", _bits(D(2026, 12, 1), every), stops_new)]
    jv = [("2026-12-01", _bits(D(2026, 12, 1), every), stops_vyl)]
    files = {
        "NX-PI-01_CZ_CISJR-JDF_LINE-5_20261209.xml": netex_jdf("700001", "2025-12-14", "2027-12-11", jo),
        "NX-PI-01_CZ_CISJR-JDF_LINE-7_20261209.xml": netex_jdf("700001", "2026-12-13", "2027-12-11", jn),
        # výluka od stejného dne jako nová verze, ale jen do 15. 12. -> 13.-15. 12. platí výluka
        "NX-PI-01_CZ_CISJR-JDF_LINE-6_20261209.xml": netex_jdf("700001", "2026-12-13", "2026-12-15", jv, detour=True),
    }
    src = Sources(bus=[_zip(tmp_path / "bus.zip", files)])
    out = tmp_path / "g.zip"
    cisjr.build(out, WIN, src, _coords(["X,1", "X,2"]))
    g = _read(out)
    by_dep = {_times(g, t["trip_id"])[0][1]: _dates(g, t["trip_id"]) for t in g["trips.txt"]}
    assert by_dep == {"07:00:00": ["20261211", "20261212"],
                      "07:30:00": ["20261213", "20261214", "20261215"],
                      "07:05:00": ["20261216", "20261217"]}


def test_rail_offsets_reroute_and_unlocated(tmp_path):
    days = [D(2026, 12, 13) + dt.timedelta(days=i) for i in range(10)]
    base_stops = [("CZ54001", "Alfa", None, 0, "23:58:00", 0, None),
                  ("CZ54002", "Průjezd", "00:10:00", 1, "00:10:00", 1, "noBoardingOrAlighting"),
                  ("CZ54003", "Gama", "00:30:00", 1, "00:31:00", 1, None),
                  ("DE80001", "Ausland", "00:50:00", 1, None, 0, None)]
    base = netex_rail("PA/0054/KT----00001A/00/2027/", "2026-12-13", _bits(D(2026, 12, 13), days), base_stops)
    rer_stops = [("CZ54001", "Alfa", None, 0, "22:00:00", 0, None), ("CZ54003", "Gama", "22:40:00", 0, None, 0, None)]
    rer = netex_rail("PA/0054/--KADR000001/01/2027/", "2026-12-15", "1", rer_stops,
                     related="PA/0054/KT----00001A/00/2027/", orig=("2026-12-15", "1"))
    p1 = _zip(tmp_path / "NeTEx_GVD2027.zip",
              {"NX-PI-01_CZ_CISJR-CZPTT_Train-PA-0054-KT----00001A-00-2027_20261101.xml": base})
    p2 = _zip(tmp_path / "NeTEx_GVD2027_updates_2026-12.zip",
              {"NX-PI-01_CZ_CISJR-CZPTT_Train-PA-0054---KADR000001-01-2027_20261207.xml": rer})
    out = tmp_path / "g.zip"
    st = cisjr.build(out, WIN, Sources(rail=[("netex_zip", p1), ("netex_zip", p2)]),
                     _coords(codes=["CZ54001", "CZ54002", "CZ54003"]))
    g = _read(out)
    trips = {t["cis_id"]: t["trip_id"] for t in g["trips.txt"]}
    t_base, t_rer = trips["PA/0054/KT----00001A/00/2027/"], trips["PA/0054/--KADR000001/01/2027/"]
    # průjezd vynechán, zastávka v zahraničí bez souřadnic vynechána, čas po půlnoci > 24 h
    assert _times(g, t_base) == [("23:58:00", "23:58:00", "0", "0"), ("24:30:00", "24:31:00", "0", "0")]
    assert _dates(g, t_base) == ["20261213", "20261214", "20261216", "20261217"]
    assert _dates(g, t_rer) == ["20261215"]
    assert st["stops_unlocated"] == 1 and st["stop_times_unlocated"] == 1
    r = next(r for r in g["routes.txt"] if r["route_id"] == "V4370")
    assert (r["route_type"], r["route_short_name"]) == ("2", "Os 4370")
    assert next(a for a in g["agency.txt"])["agency_name"] == "České dráhy, a.s."


def test_czptt_passes_cancel_and_negative_offset(tmp_path):
    every = "1" * 30
    locs = [("53179", "Ústí n. L. hl. n.", [("ALD", "10:17:00", 0)], {"0001"}, "C3"),
            ("58109", "Průjezd", [("ALA", "10:19:00", 0), ("ALD", "10:19:00", 0)], set(), "C3"),
            ("55829", "Kolej A", [("ALA", "10:24:00", 0)], {"0001", "0029"}, "C3"),     # jen výstup
            ("55829", "Kolej A", [("ALD", "10:26:00", 0)], {"0001", "0030"}, "C3"),     # stejná stanice, jiná kolej
            ("55819", "Služební", [("ALA", "10:30:00", 0), ("ALD", "10:31:00", 0)], {"0001"}, "C4"),  # úsek Sv
            ("55839", "Konec", [("ALA", "10:40:00", 0)], {"0001"}, "C3")]
    base = czptt("KT-----8873A", "2026-12-13", every, locs)
    night = czptt("KT-----9999A", "2026-12-14", every, [
        ("54100", "Hranice", [("ALD", "23:50:00", -1)], {"0001"}, "C2"),
        ("54101", "Dále", [("ALA", "00:20:00", 0)], {"0001"}, "C2")], otn="440")
    p = _zip(tmp_path / "JR2027.zip", {"PA_0054_KT-----8873A_00_2027.xml": base, "PA_0054_KT-----9999A_00_2027.xml": night})
    mdir = tmp_path / "szdc" / "2027" / "2026-12"
    mdir.mkdir(parents=True)
    (mdir / "cancel_PA_0054_KT-----8873A_00_2027_20261215.xml.zip").write_bytes(
        gzip.compress(czptt_cancel("KT-----8873A", "2026-12-15", "11").encode()))
    out = tmp_path / "g.zip"
    cisjr.build(out, WIN, Sources(rail=[("czptt_zip", p), ("czptt_dir", mdir)]),
                _coords(codes=["CZ53179", "CZ58109", "CZ55829", "CZ55819", "CZ55839", "CZ54100", "CZ54101"]))
    g = _read(out)
    trips = {t["cis_id"]: t["trip_id"] for t in g["trips.txt"]}
    tb = trips["PA/0054/KT-----8873A/00/2027/"]
    # průjezd a úsek Sv vynechány, dvojí výskyt stanice sloučen (příjezd z 1., odjezd z 2., nástup povolen)
    assert [(r["stop_id"], r["arrival_time"], r["departure_time"], r["pickup_type"], r["drop_off_type"])
            for r in g["stop_times.txt"] if r["trip_id"] == tb] == [
        ("RCZ53179", "10:17:00", "10:17:00", "0", "0"), ("RCZ55829", "10:24:00", "10:26:00", "3", "0"),
        ("RCZ55839", "10:40:00", "10:40:00", "0", "0")]
    assert _dates(g, tb) == ["20261213", "20261214", "20261217"]     # 15. a 16. 12. odřeknuto
    tn = trips["PA/0054/KT-----9999A/00/2027/"]
    # kalendář platí od hranice (offset -1): odjezd 23:50 předchozího dne -> den jízdy o den dřív
    assert _times(g, tn) == [("23:50:00", "23:50:00", "0", "0"), ("24:20:00", "24:20:00", "0", "0")]
    assert _dates(g, tn) == [f"202612{d}" for d in range(13, 18)]
    assert next(r for r in g["routes.txt"] if r["route_id"] == "V1342")["route_short_name"] == "Sp 1342"


def test_mhd_bus_mode_fix_and_prepare(tmp_path, monkeypatch):
    """DrahyMestske s TransportMode=bus -> tramvaj/trolejbus - výstup přečte izochrony.gtfs.prepare."""
    days = [D(2026, 12, 1) + dt.timedelta(days=i) for i in range(30)]
    tram = [("Ostrava,,Hlavní nádraží", None, "23:55:00", None, None, None),
            ("Ostrava,,Dubina", "00:25:00", None, None, None, None)]
    files = {"NX-PI-01_CZ_CISJR-JDF_LINE-1_20261209.xml": netex_jdf("915001", "2026-01-01", "2027-12-31",
                                                                     [("2026-12-01", _bits(D(2026, 12, 1), days), tram)]),
             "NX-PI-01_CZ_CISJR-JDF_LINE-2_20261209.xml": netex_jdf("915101", "2026-01-01", "2027-12-31",
                                                                     [("2026-12-01", _bits(D(2026, 12, 1), days), tram)])}
    out = tmp_path / "g.zip"
    cisjr.build(out, WIN, Sources(mhd=[_zip(tmp_path / "mhd.zip", files)]),
                _coords(["Ostrava,Hlavní nádraží", "Ostrava,Dubina"]))
    g = _read(out)
    assert {r["cis_licence"]: r["route_type"] for r in g["routes.txt"]} == {"915001": "0", "915101": "11"}

    from izochrony import config as C
    from izochrony import gtfs
    monkeypatch.setattr(C, "GTFS_DIR", tmp_path / "gtfs")
    gtfs.prepare(out, feed="cisjr_test")
    feed = gtfs.Feed("cisjr_test")
    assert feed.valid_range() == (D(2026, 12, 11), D(2026, 12, 17))
    tt = gtfs.Timetable.for_date(feed, D(2026, 12, 12))
    # 4 spoje: oba z 12. 12. + oba z 11. 12. po půlnoci - ranní z 13. 12. (0:00-6:00) zde nejsou
    assert tt.n_trips == 4
    # 23:55 -> 24:25: z předchozího dne posunuto o -24 h
    assert sorted(set(tt.st_dep.tolist())) == [-300, 1500, 86100, 87900]


def test_coords_abbreviations_town_vote_and_local_search():
    ci = CoordIndex()
    ci.add_layer("a", [("Olomouc,Envelopa", 49.60, 17.25), ("Olomouc,Hodolany", 49.59, 17.29),
                       ("Jihlava,Divadlo", 49.40, 15.59), ("Jihlava,Tylova", 49.39, 15.58),
                       ("Opava,Divadlo", 49.94, 17.90), ("Opava,Tylova", 49.93, 17.89)])
    ci.add_layer("b", [("Hlavní nádraží", 49.592, 17.278), ("Náměstí Hrdinů", 49.595, 17.247),
                       ("Hlavní nádraží", 50.083, 14.436)])     # stejný název v Praze - mimo okolí Olomouce
    assert cisjr.loose_key("Olomouc,,hl.nádr.") == cisjr.loose_key("Olomouc, hlavní nádraží")
    lat, lon, src = ci.bus("Olomouc,,hl.nádr.")
    assert (round(lat, 3), round(lon, 3), src) == (49.592, 17.278, "b_obec")
    assert ci.bus("Olomouc,Nám.Hrdinů")[:2] == (49.595, 17.247)
    assert ci.bus("Zlín,hl.nádr.") is None                     # obec bez známých zastávek
    assert ci.town_hint(["Divadlo", "Tylova"], []) is None      # Jihlava i Opava: nerozhodnutelné
    assert ci.town_hint(["Divadlo", "Tylova"], ["Opava"]) == "Opava"
    assert ci.town_hint(["Divadlo", "Tylova", "Neznámá"], ["Hradec"]) is None
    assert ci.town_hint(["Divadlo"], []) is None                # jeden hlas nestačí


def test_town_hint_keeps_known_bare_names():
    """Holý název obce se známou polohou ('Senorady') se nepřejmenuje - 'Divadlo' dostane obec linky."""
    ci = CoordIndex()
    ci.add_layer("jrutil", [("Senorady", 49.12, 16.24), ("Opava,Kylešovice", 49.93, 17.92), ("Opava,Divadlo", 49.94, 17.90),
                            ("Jihlava,Divadlo", 49.40, 15.59)], bare_ok=True)
    ci.add_layer("osm", [("Hlavní nádraží", 50.083, 14.436)])  # holý název v OSM/PID: jen s obcí nebo okolím
    assert ci.bus("Hlavní nádraží") is None and ci.bus("Senorady")[:2] == (49.12, 16.24)
    names = ["Opava,Kylešovice", "Senorady", "Divadlo"]
    j = cisjr.Journey(1, [("J", cisjr.name_key(n), n, 0, 0, 0, 0) for n in names], ("L1",) * 9, "", "x")
    cisjr.apply_town_hint([(j, {})], ci, {"public": "1"})
    assert [s[2] for s in j.stops] == ["Opava,Kylešovice", "Senorady", "Opava,Divadlo"]
    assert ci.bus(j.stops[2][2])[:2] == (49.94, 17.90)


def test_stop_located_by_trip_neighbours(tmp_path):
    """'Fryštát,aut.nádr.': obec v JDF je jen část města -> hledá se u sousedních zastávek spoje."""
    ci = CoordIndex()
    ci.add_layer("a", [("Karviná,Hlavní", 49.854, 18.541), ("Karviná,Ráj", 49.850, 18.570)])
    ci.add_layer("b", [("Autobusové nádraží", 49.856, 18.545), ("Autobusové nádraží", 50.20, 15.83)])
    days = [D(2026, 12, 14)]
    stops = [("Karviná,,Hlavní", None, "07:00:00", None, None, None), ("Fryštát,,aut.nádr.", "07:05:00", None, None, None, None),
             ("Karviná,,Ráj", "07:15:00", None, None, None, None)]
    xml = netex_jdf("870001", "2026-01-01", "2027-12-31", [("2026-12-01", _bits(D(2026, 12, 1), days), stops)])
    out = tmp_path / "g.zip"
    cisjr.build(out, WIN, Sources(bus=[_zip(tmp_path / "bus.zip", {"NX-PI-01_CZ_CISJR-JDF_LINE-1_20261209.xml": xml})]), ci)
    g = _read(out)
    s = {r["stop_name"]: r for r in g["stops.txt"]}
    assert (s["Fryštát,aut.nádr."]["stop_lat"], s["Fryštát,aut.nádr."]["cis_coord_source"]) == ("49.856000", "b_okoli")
    assert len(_times(g, "b1")) == 3


def test_same_name_village_elsewhere_relocated_per_trip(tmp_path):
    """'Ves,obec' a 'Ves,náves' mají podle názvu polohu stejnojmenné obce o 250 km dál: spoj by tam
    "letěl". Pro tento spoj se najdou stejnojmenné zastávky u jeho sousedů - vzdálená zůstane jiným spojům."""
    ci = CoordIndex()
    ci.add_layer("a", [("Obec,A", 50.00, 14.00), ("Ves,obec", 49.00, 17.00), ("Ves,náves", 49.001, 17.001),
                       ("Obec,D", 50.03, 14.03), ("Daleko,X", 49.01, 17.01)])
    ci.add_layer("b", [("Ves,obec", 50.012, 14.012), ("Ves", 50.016, 14.016)])
    days = [D(2026, 12, 14)]
    near = [("Obec,,A", None, "07:00:00", None, None, None), ("Ves,,obec", "07:05:00", "07:05:00", None, None, None),
            ("Ves,,náves", "07:07:00", "07:07:00", None, None, None), ("Obec,,D", "07:15:00", None, None, None, None)]
    far = [("Ves,,obec", None, "08:00:00", None, None, None), ("Daleko,,X", "08:05:00", None, None, None, None)]
    xml = netex_jdf("870003", "2026-01-01", "2027-12-31", [("2026-12-01", _bits(D(2026, 12, 1), days), near),
                                                          ("2026-12-01", _bits(D(2026, 12, 1), days), far)])
    out = tmp_path / "g.zip"
    st = cisjr.build(out, WIN, Sources(bus=[_zip(tmp_path / "bus.zip", {"NX-PI-01_CZ_CISJR-JDF_LINE-1_20261209.xml": xml})]), ci)
    g = _read(out)
    by_id = {r["stop_id"]: r for r in g["stops.txt"]}
    seq = [by_id[r["stop_id"]] for r in g["stop_times.txt"] if r["trip_id"] == "b1"]
    assert [r["stop_name"] for r in seq] == ["Obec,A", "Ves,obec", "Ves,náves", "Obec,D"]
    assert (seq[1]["stop_lat"], seq[1]["cis_coord_source"]) == ("50.012000", "b_spoj")
    assert (seq[2]["stop_lat"], seq[2]["cis_coord_source"]) == ("50.016000", "b_spoj")
    far_seq = [by_id[r["stop_id"]] for r in g["stop_times.txt"] if r["trip_id"] == "b2"]
    assert far_seq[0]["stop_lat"] == "49.000000"          # vzdálený spoj má původní polohu
    assert st["stop_times_relocated"] == 2 and st["stops_teleport"] == 0


def test_implausible_stop_position_is_dropped(tmp_path):
    """Zastávka s chybnou polohou (spoj by jel > 150 km/h tam i zpět) ztratí souřadnice - sousedé ne."""
    ci = CoordIndex()
    ci.add_layer("a", [("Obec,A", 50.00, 14.00), ("Obec,B", 49.00, 17.00), ("Obec,C", 50.01, 14.01), ("Obec,D", 50.02, 14.02)])
    days = [D(2026, 12, 14), D(2026, 12, 15)]
    stops = [("Obec,,A", None, "07:00:00", None, None, None), ("Obec,,B", "07:05:00", "07:05:00", None, None, None),
             ("Obec,,C", "07:10:00", "07:10:00", None, None, None), ("Obec,,D", "07:15:00", None, None, None, None)]
    xml = netex_jdf("870002", "2026-01-01", "2027-12-31", [("2026-12-01", _bits(D(2026, 12, 1), days), stops)] * 2)
    out = tmp_path / "g.zip"
    st = cisjr.build(out, WIN, Sources(bus=[_zip(tmp_path / "bus.zip", {"NX-PI-01_CZ_CISJR-JDF_LINE-1_20261209.xml": xml})]), ci)
    g = _read(out)
    assert {s["stop_name"] for s in g["stops.txt"]} == {"Obec,A", "Obec,C", "Obec,D"}
    assert st["stops_teleport"] == 1 and st["trips"] == 2
    assert [r["stop_sequence"] for r in g["stop_times.txt"] if r["trip_id"] == "b1"] == ["1", "2", "3"]
