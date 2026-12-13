from coderepoanalyzer.typeparse import java_short, java_type, py_type, split_top


def test_py_optional_and_unions():
    assert py_type("Optional[Owner]")["main"] == "Owner"
    assert py_type("Owner | None")["main"] == "Owner"
    assert py_type('"models.Owner"')["main"] == "models.Owner"
    assert py_type("int")["main"] is None
    assert py_type("Union[A, B]")["main"] is None


def test_py_containers_expose_element_type():
    t = py_type("list[Owner]")
    assert t["main"] is None and t["elem"] == "Owner" and t["names"] == ["Owner"]
    assert py_type("Mapped[List['Pet']]").get("elem") == "Pet"
    assert py_type("dict[str, Owner]")["names"] == ["Owner"]


def test_py_generic_class_keeps_head():
    assert py_type("Repository[User]")["main"] == "Repository"


def test_java_generics_and_arrays():
    t = java_type("Map<String, List<Pet>>")
    assert t["main"] == "Map" and [a["main"] for a in t["args"]] == ["String", "List"]
    assert t["names"] == ["Map", "String", "List", "Pet"]
    assert java_type("int")["main"] is None
    assert java_type("String...").get("array") and java_type("Owner[]")["main"] == "Owner"
    assert java_type("@Valid Owner")["main"] == "Owner"
    assert java_type("? extends Base")["main"] == "Base"


def test_java_short_signature():
    assert java_short("Map<String, List<Pet>>") == "Map"
    assert java_short("String...") == "String..."


def test_split_top_ignores_nested_separators():
    assert split_top("a, b[c, d], e") == ["a", "b[c, d]", "e"]
