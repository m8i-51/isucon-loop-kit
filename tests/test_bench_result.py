import json

from isuctl.bench_result import parse_bench_output, record_bench_result


def test_parse_bench_output_prefers_the_last_score_and_pass_flag():
    text = "score: 10\n" '{"pass": false, "score": 20}\n' "スコア: 30\nPASS"
    score, explicit = parse_bench_output(text)
    assert score == 30
    assert explicit is True


def test_parse_bench_output_reads_json_bool_and_ignores_counts():
    score, explicit = parse_bench_output(
        '{"score": 0, "passed": false, "success": 4, "fail": 1}\n'
    )
    assert score == 0
    assert explicit is False


def test_parse_bench_output_without_a_score():
    score, explicit = parse_bench_output("status 200\nrequests 10\n")
    assert score is None
    assert explicit is None


def test_record_bench_result_appends_and_keeps_timestamp(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    path = record_bench_result(
        '{"ok": true, "score": 15}\n',
        returncode=0,
        transport="compose",
        build="c0",
    )
    record_bench_result("FAIL\n", returncode=0, transport="ssh", build="c1")
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert rows[0]["score"] == 15
    assert rows[0]["passed"] is True
    assert rows[0]["transport"] == "compose"
    assert rows[0]["build"] == "c0"
    assert rows[0]["timestamp"]
    assert rows[1]["score"] is None
    assert rows[1]["passed"] is False
    assert rows[1]["transport"] == "ssh"
    assert rows[1]["build"] == "c1"
    assert isinstance(rows[0]["timestamp"], str)
    assert isinstance(rows[1]["timestamp"], str)


def test_nonzero_exit_is_a_failure_even_when_output_says_pass(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    path = record_bench_result(
        '{"pass": true, "score": 9}\n', returncode=2, transport="compose"
    )
    row = json.loads(path.read_text(encoding="utf-8"))
    assert row["score"] == 9
    assert row["passed"] is False
