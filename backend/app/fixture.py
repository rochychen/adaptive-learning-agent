TOPIC_ID = "python-basics"
DOCUMENT_ID = "fixture-python-basics"
OPEN_PRACTICE_ID = "open-topic-practice"


def question(question_id, kind, stem, options, correct_option, explanation, source, *, document_id=DOCUMENT_ID):
    return {
        "id": question_id,
        "version": 1,
        "type": kind,
        "stem": stem,
        "options": [{"id": str(index), "text": text} for index, text in enumerate(options, 1)],
        "correct_option_id": str(correct_option),
        "explanation": explanation,
        "source": {"document_id": document_id, **source},
    }


QUESTIONS = [
    question(
        "py-list-01", "single_choice", "哪个表达式会创建一个空列表？",
        ["[]", "()", "{}"], 1, "方括号字面量 [] 创建空列表。",
        {"line": 1, "excerpt": "列表使用方括号表示，例如空列表 []。"},
    ),
    question(
        "py-range-01", "true_false", "range(3) 包含整数 3。",
        ["正确", "错误"], 2, "range(3) 依次产生 0、1、2，停止值不包含在内。",
        {"line": 2, "excerpt": "range(stop) 从 0 开始，停止值 stop 不包含在内。"},
    ),
    question(
        "py-len-01", "single_choice", "len([10, 20, 30]) 的返回值是多少？",
        ["2", "3", "30"], 2, "len() 返回元素个数，此列表含 3 个元素。",
        {"line": 3, "excerpt": "len() 返回列表包含的元素个数。"},
    ),
]


# Each tier has its own question bank. The original three remain the first round.
def _bank(items, first_line):
    return [
        question(key, "single_choice", stem, options, correct, explanation,
                 {"line": first_line + index, "excerpt": excerpt})
        for index, (key, stem, options, correct, explanation, excerpt) in enumerate(items)
    ]


QUESTION_BANK = {
    "foundation": QUESTIONS + _bank([
        ("py-type-01", "哪个值是字符串？", ["42", "'42'", "True"], 2, "引号包围的是字符串。", "Python 字符串字面量写在成对引号中。"),
        ("py-count-01", "len('abc') 的结果是什么？", ["0", "2", "3"], 3, "字符串含 3 个字符。", "对字符串调用 len() 会返回字符的数量。"),
        ("py-key-01", "哪种类型存储键和值的映射？", ["字典", "整数", "元组"], 1, "字典中的每个条目对应一个键和值。", "字典保存键和值之间的映射。"),
        ("py-index-01", "如何读取列表 values 的第一个元素？", ["values[1]", "values[0]", "values[-1]"], 2, "第一个元素的下标为 0。", "序列使用从 0 开始的正向索引。"),
        ("py-tuple-01", "哪一种容器的元素位置不能直接重新赋值？", ["列表", "字典", "元组"], 3, "元组元素所在位置不可重新赋值。", "元组是不可变序列，不能直接给某个下标重新赋值。"),
        ("py-set-01", "哪种容器常用于去除重复值？", ["集合", "字符串", "列表"], 1, "集合中不存在重复元素。", "集合保存互不相同的元素，可用于去重。"),
    ], 4),
    "intermediate": _bank([
        ("py-loop-02", "range(2, 5) 会依次产生哪些值？", ["2、3、4", "2、3、4、5", "3、4、5"], 1, "起点 2 包含在内，停止值 5 不包含。", "range(start, stop) 包含 start，排除 stop。"),
        ("py-slice-02", "values = [10, 20, 30, 40] 时，values[1:3] 等于？", ["[10, 20, 30]", "[20, 30]", "[20, 30, 40]"], 2, "切片读取下标 1 和 2。", "序列切片 [start:stop] 包含 start，排除 stop。"),
        ("py-dict-02", "对空字典 d 执行 d.get('a', 0)，结果是？", ["None", "KeyError", "0"], 3, "键不存在时 get() 返回传入的默认值。", "dict.get(key, default) 在键缺失时返回 default。"),
        ("py-index-02", "[10, 20, 30][-2] 的值是什么？", ["10", "20", "30"], 2, "负下标 -2 指向从末尾数第二个元素。", "序列支持负索引，-1 从末尾开始。"),
        ("py-logic-02", "not (True and False) 的值是？", ["True", "False", "None"], 1, "and 的结果为 False，再取反得到 True。", "两个布尔值同时为真时 and 才为真，not 取反。"),
        ("py-membership-02", "对 d = {'a': 1} 判断 1 in d，会得到？", ["True", "False", "TypeError"], 2, "字典的 in 运算检查键。", "在字典上使用 in 时，Python 检查成员是否是键。"),
    ], 10),
    "challenge": _bank([
        ("py-alias-03", "执行 a = [1]; b = a; b.append(2) 后，a 的值是什么？", ["[1]", "[2]", "[1, 2]"], 3, "a 和 b 指向同一个可变列表。", "变量赋值不会复制列表。两个变量引用同一个列表时，原地修改对两边都可见。"),
        ("py-copy-03", "执行 a = [[1]]; b = a[:]; b[0].append(2) 后，a 的值是什么？", ["[[1, 2]]", "[[1]]", "[1, 2]"], 1, "切片只复制外层列表，内部列表仍共享。", "完整切片对列表执行浅复制，嵌套的可变元素仍引用同一个对象。"),
        ("py-option-03", "公式 d.get('size', 5) 中，若 d['size'] 已保存 0，返回什么？", ["5", "0", "None"], 2, "键存在，值为 0 时仍返回该键的值。", "dict.get() 只在键不存在时使用默认值，值为零也照常返回。"),
    ], 16),
}
