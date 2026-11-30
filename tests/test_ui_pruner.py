"""Тесты агрессивного сжатия UI-дерева и кэша элементов."""

from __future__ import annotations

import re

import pytest

from adb_mcp.ui_pruner import PrunedUi, UiCache, find_nodes, node_label, parse_dump, prune_dump

SCREEN = (1080, 2400)


def _by_id(result: PrunedUi, resource_id: str):
    for node in result.nodes:
        if node.resource_id == resource_id:
            return node
    raise AssertionError(f"элемент {resource_id} не найден в прунинге")


def test_parse_dump_strips_adb_noise(sample_dump: str):
    assert "UI hierchary dumped to: /dev/tty" in sample_dump
    root = parse_dump(sample_dump)
    assert root.tag == "hierarchy"
    assert len(list(root)) >= 1


def test_parse_dump_rejects_garbage():
    with pytest.raises(ValueError, match="hierarchy"):
        parse_dump("<html><body>не XML</body></html>")
    with pytest.raises(ValueError):
        parse_dump("")


def test_parse_dump_tolerates_control_chars(tiny_dump: str):
    noisy = tiny_dump.replace("<hierarchy", "<hierarchy\x07", 1)
    root = parse_dump(noisy)
    assert root.tag == "hierarchy"


def test_pruned_text_marks_rotated_screen(tiny_dump: str):
    """В ландшафте width/height меняются местами — ориентация должна быть видна в выдаче."""

    rotated = tiny_dump.replace('<hierarchy rotation="0"', '<hierarchy rotation="1"', 1)
    turned = prune_dump(rotated, screen=(2400, 1080))
    assert "# screen 2400x1080 rotation 90°" in turned.text

    portrait = prune_dump(tiny_dump, screen=(1080, 2400))
    assert "# screen 1080x2400" in portrait.text
    assert "rotation" not in portrait.text

    # ориентация из аргумента важнее атрибута дампа: дамп мог сняться в момент поворота
    explicit = prune_dump(tiny_dump, screen=(2400, 1080), rotation=1)
    assert "# screen 2400x1080 rotation 90°" in explicit.text

    upside_down = tiny_dump.replace('<hierarchy rotation="0"', '<hierarchy rotation="2"', 1)
    assert "# screen 1080x2400 rotation 180°" in prune_dump(upside_down, screen=(1080, 2400)).text


def test_offscreen_filter_uses_rotated_dimensions():
    """Узел правее портретной ширины не «невидим»: в ландшафте рабочая область 2400x1080."""

    raw = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><hierarchy rotation="1">'
        '<node index="0" text="Wide button" resource-id="com.example.app:id/wide" '
        'class="android.widget.Button" package="com.example.app" bounds="[1500,200][1900,320]" clickable="true" />'
        "</hierarchy>"
    )

    landscape = prune_dump(raw, screen=(2400, 1080))
    assert "Wide button" in landscape.text

    stale_portrait = prune_dump(raw, screen=(1080, 2400))
    assert "Wide button" not in stale_portrait.text


def test_center_coordinates_from_bounds(tiny_dump: str):
    result = prune_dump(tiny_dump, screen=SCREEN)
    assert _by_id(result, "com.example.app:id/email").cx == 540
    assert _by_id(result, "com.example.app:id/email").cy == 440
    assert _by_id(result, "com.example.app:id/signin").bounds == (60, 1440, 1020, 1560)
    assert (_by_id(result, "com.example.app:id/signin").cx, _by_id(result, "com.example.app:id/signin").cy) == (540, 1500)
    assert _by_id(result, "com.example.app:id/remember").cx == 280
    assert _by_id(result, "com.example.app:id/remember").cy == 1640


def test_empty_containers_are_dropped(tiny_dump: str):
    result = prune_dump(tiny_dump, screen=SCREEN)
    ids = {node.resource_id for node in result.nodes}
    # Пустые обёртки (без текста, content-desc и интерактивности) исчезают целиком.
    assert "com.example.app:id/toolbar" not in ids
    # Их полезные потомки всплывают вверх.
    assert "com.example.app:id/email" in ids
    assert "com.example.app:id/item_1" in ids
    assert "com.example.app:id/item_2" in ids

    for node in result.nodes:
        assert node.text or node.content_desc or node.interactive or node.cls.endswith(
            ("Button", "EditText", "CheckBox", "RecyclerView")
        ), f"бесполезный узел остался в выдаче: {node.cls} {node.resource_id}"


def test_decorative_and_invisible_nodes_are_dropped(tiny_dump: str):
    result = prune_dump(tiny_dump, screen=SCREEN)
    ids = {node.resource_id for node in result.nodes}
    assert "com.example.app:id/decorative" not in ids  # ImageView без content-desc
    assert "com.example.app:id/offscreen" not in ids  # вне экрана / пустой visible-bounds
    assert result.dropped_invisible >= 1


def test_indexes_are_sequential_and_unique(tiny_dump: str):
    result = prune_dump(tiny_dump, screen=SCREEN)
    indexes = [node.index for node in result.nodes]
    assert indexes == list(range(1, len(indexes) + 1))
    assert len(set(indexes)) == len(indexes)


def test_password_content_is_not_leaked(tiny_dump: str):
    node = _by_id(prune_dump(tiny_dump, screen=SCREEN), "com.example.app:id/password")
    assert node.password is True
    assert node.text is None
    assert "secret123" not in prune_dump(tiny_dump, screen=SCREEN).text


def test_compression_is_over_70_percent(sample_dump: str, home_dump: str):
    for dump in (sample_dump, home_dump):
        result = prune_dump(dump, screen=SCREEN)
        assert result.reduction_percent > 70, (result.raw_bytes, result.pruned_bytes)
        assert result.pruned_bytes < result.raw_bytes
        assert "# kept" in result.text


def test_compression_on_tiny_fixture(tiny_dump: str):
    result = prune_dump(tiny_dump, screen=SCREEN)
    assert result.reduction_percent > 60
    assert result.kept == len(result.nodes)
    assert result.raw_bytes > 2000


def test_text_reports_byte_stats_matching_fields(tiny_dump: str):
    """В последней строке ответа — честная статистика raw/pruned/процент."""
    result = prune_dump(tiny_dump, screen=SCREEN)
    line = result.text.splitlines()[-1]
    match = re.fullmatch(r"# размер: raw (\d+) B → (\d+) B \(-([\d.]+)%\)", line)
    assert match, line
    assert int(match.group(1)) == result.raw_bytes
    assert int(match.group(2)) == result.pruned_bytes
    assert float(match.group(3)) == pytest.approx(result.reduction_percent)


def test_only_interactive_filter(tiny_dump: str):
    result = prune_dump(tiny_dump, only_interactive=True, screen=SCREEN)
    assert result.interactive_only is True
    for node in result.nodes:
        assert node.interactive or node.cls.endswith(("Button", "EditText", "CheckBox"))
    ids = {node.resource_id for node in result.nodes}
    assert "com.example.app:id/signin" in ids
    assert "com.example.app:id/item_1" not in ids  # неинтерактивный текст отсекается


def test_only_interactive_keeps_descendants_and_borrows_labels(tiny_dump: str):
    result = prune_dump(tiny_dump, only_interactive=True, screen=SCREEN)
    by_id = {node.resource_id: node for node in result.nodes}

    # кликабельный контейнер не «съедает» интерактивных потомков
    for resource_id in (
        "com.example.app:id/list",
        "com.example.app:id/menu",
        "com.example.app:id/signin",
        "com.example.app:id/remember",
    ):
        assert resource_id in by_id, resource_id

    # у кликабельного контейнера без текста берётся подпись содержательного потомка
    assert by_id["com.example.app:id/list"].text == "Item one"

    # в обычном режиме подписи не заимствуются
    full = {node.resource_id: node for node in prune_dump(tiny_dump, screen=SCREEN).nodes}
    assert full["com.example.app:id/list"].text is None


def test_scrollable_container_does_not_steal_child_label():
    raw = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><hierarchy rotation="0">'
        '<node index="0" text="" resource-id="com.example.app:id/scroller" class="android.widget.ScrollView" '
        'package="com.example.app" bounds="[0,0][400,400]" scrollable="true" clickable="false">'
        '<node index="1" text="Item one" resource-id="com.example.app:id/item" class="android.widget.TextView" '
        'package="com.example.app" bounds="[0,20][200,60]" clickable="false" />'
        "</node></hierarchy>"
    )
    result = prune_dump(raw, only_interactive=True, screen=SCREEN)
    assert len(result.nodes) == 1
    assert result.nodes[0].resource_id == "com.example.app:id/scroller"
    assert result.nodes[0].scrollable is True
    assert result.nodes[0].text is None

    # без only_interactive обёртка-скролл остаётся вместе с подписанным потомком
    plain = prune_dump(raw, screen=SCREEN)
    assert {node.resource_id for node in plain.nodes} == {"com.example.app:id/scroller", "com.example.app:id/item"}


def test_clickable_row_collapses_with_its_label():
    """Клик-строка с одним текстовым потомком = один элемент с подписью и id строки."""
    raw = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><hierarchy rotation="0">'
        '<node index="0" text="" resource-id="com.example.app:id/row" class="android.widget.LinearLayout" '
        'package="com.example.app" bounds="[0,100][400,220]" clickable="true">'
        '<node index="1" text="Item one" resource-id="com.example.app:id/row_title" class="android.widget.TextView" '
        'package="com.example.app" bounds="[10,120][200,170]" clickable="false" />'
        "</node></hierarchy>"
    )
    result = prune_dump(raw, screen=SCREEN)
    assert len(result.nodes) == 1
    node = result.nodes[0]
    assert node.resource_id == "com.example.app:id/row"
    assert node.text == "Item one"
    assert node.clickable is True
    assert node.bounds == (0, 100, 400, 220)  # тап по всей строке, а не по подписи


def test_one_line_per_element_and_format(tiny_dump: str):
    result = prune_dump(tiny_dump, screen=SCREEN)
    lines = [line for line in result.text.splitlines() if line.startswith("#") and not line.startswith("# kept")]
    element_lines = [line for line in lines if line.split(" ")[0].startswith("#") and line.split(" ")[0][1:].isdigit()]
    assert len(element_lines) == result.kept
    sample_line = next(line for line in element_lines if "signin" in line)
    assert "[Btn]" in sample_line
    assert '"Sign in"' in sample_line
    assert "center=(540,1500)" in sample_line
    assert "bounds=[60,1440][1020,1560]" in sample_line


def test_max_nodes_cap(tiny_dump: str):
    result = prune_dump(tiny_dump, max_nodes=3, screen=SCREEN)
    assert result.truncated is True
    assert len(result.nodes) == 3
    assert "ПОКАЗАНО ПЕРВЫХ 3" in result.text


def test_generation_and_mapping_shape(tiny_dump: str):
    result = prune_dump(tiny_dump, generation=4, screen=SCREEN)
    mapping = result.mapping
    assert set(mapping) == {node.index for node in result.nodes}
    cx, cy, metadata = mapping[1]
    assert (cx, cy) == (mapping[1][0], mapping[1][1])
    assert metadata["index"] == 1
    assert metadata["cx"] == cx and metadata["cy"] == cy
    assert metadata["class"].startswith(("android.", "androidx."))


def test_cache_stores_index_to_center_mapping(tiny_dump: str):
    cache = UiCache()
    result = prune_dump(tiny_dump, screen=SCREEN)

    generation = cache.store("emulator-5554", result.nodes, screen=SCREEN)
    assert generation == 1
    assert cache.generation("emulator-5554") == 1

    mapping = cache.mapping("emulator-5554")
    assert mapping is not None
    first = mapping[result.nodes[0].index]
    assert first[0] == result.nodes[0].cx
    assert first[1] == result.nodes[0].cy
    assert first[2]["resource_id"]

    entry = cache.entry("emulator-5554")
    assert entry is not None
    assert 999 not in entry.nodes  # несуществующий индекс → stale

    second = cache.store("emulator-5554", result.nodes, screen=SCREEN)
    assert second == 2

    cache.invalidate("emulator-5554")
    assert cache.entry("emulator-5554") is None


def test_cache_is_isolated_per_device(tiny_dump: str):
    cache = UiCache()
    result = prune_dump(tiny_dump, screen=SCREEN)
    cache.store("emulator-5554", result.nodes)
    cache.store("RZ8T1234", result.nodes[:2])
    assert len(cache.entry("emulator-5554").nodes) == len(result.nodes)
    assert len(cache.entry("RZ8T1234").nodes) == 2
    cache.invalidate("RZ8T1234")
    assert cache.entry("RZ8T1234") is None
    assert cache.entry("emulator-5554") is not None


def test_real_dump_keeps_meaningful_rows(sample_dump: str):
    result = prune_dump(sample_dump, screen=SCREEN)
    assert result.kept >= 10
    assert result.raw_bytes > 20_000
    assert "center=" in result.text
    assert all(line.count("center=(") == 1 for line in result.text.splitlines() if line.startswith("#") and "[" in line)


def test_prune_handles_minimal_hierarchy():
    raw = "<?xml version='1.0'?><hierarchy rotation=\"0\"></hierarchy>"
    result = prune_dump(raw)
    assert result.nodes == []
    assert result.kept == 0
    assert result.reduction_percent >= 0.0
    assert parse_dump(raw).tag == "hierarchy"


# --- поиск элемента по тексту --------------------------------------------------
def test_node_label_prefers_text_then_content_desc_then_resource_id(tiny_dump: str):
    nodes = prune_dump(tiny_dump, screen=SCREEN).nodes
    labels = {node_label(node) for node in nodes}
    assert "user@example.com" in labels  # текст
    assert "Open menu" in labels  # content-desc вместо пустого текста
    assert "Settings" in labels


def test_find_nodes_matches_text_content_desc_and_resource_id(tiny_dump: str):
    nodes = prune_dump(tiny_dump, screen=SCREEN).nodes
    assert [node_label(node) for node in find_nodes(nodes, "email")] == ["user@example.com"]
    assert [node_label(node) for node in find_nodes(nodes, "Open menu")] == ["Open menu"]
    # запрос ищется и внутри resource-id: item_1 ⊂ com.example.app:id/item_1
    assert [node_label(node) for node in find_nodes(nodes, "item_2")] == ["Item two"]
    assert find_nodes(nodes, "") == []
    assert find_nodes(nodes, "   ") == []
    assert find_nodes(nodes, "такого нет") == []


def test_find_nodes_is_case_insensitive(tiny_dump: str):
    nodes = prune_dump(tiny_dump, screen=SCREEN).nodes
    assert [node_label(node) for node in find_nodes(nodes, "SIGN IN")] == ["Sign in"]


def test_find_nodes_puts_clickable_and_exact_matches_first(tiny_dump: str):
    nodes = prune_dump(tiny_dump, screen=SCREEN).nodes
    both = find_nodes(nodes, "item")
    assert [node_label(node) for node in both] == ["Item one", "Item two"]

    exact = find_nodes(nodes, "Item two")
    assert exact[0].resource_id == "com.example.app:id/item_2"

    # кликабельный элемент важнее некликабельного родителя с тем же словом
    menu = find_nodes(nodes, "menu")
    assert menu[0].clickable is True


def test_find_nodes_searches_interactive_subset(tiny_dump: str):
    interactive = prune_dump(tiny_dump, only_interactive=True, screen=SCREEN).nodes
    assert [node_label(node) for node in find_nodes(interactive, "email")] == ["user@example.com"]
    # в интерактивном подмножестве список представлен самим скроллируемым контейнером
    assert [node.short for node in find_nodes(interactive, "item")] == ["List"]
    assert find_nodes(interactive, "Open menu")[0].clickable is True
