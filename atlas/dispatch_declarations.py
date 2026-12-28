"""Однократная передача объявлений C# между проходами диспетчеризации."""


def _span(node):
    """
    Сохраняет тип и диапазон node в байтах, чтобы не удерживать дерево первого прохода.
    """
    return node.type, node.start_byte, node.end_byte


def _locate(root, span):
    """
    Возвращает узел текущего дерева root при точном совпадении типа и границ span.
    """
    _, start, end = span
    node = root.named_descendant_for_byte_range(start, end)
    return node if node is not None and _span(node) == span else None


class DispatchDeclarations:
    """
    Хранит только принятые целиком файлы одной модели до соседнего прохода.

    Оба прохода сами читают исходники, выбирают порядок и получают свои AST.
    В записях нет идентификаторов графа, обратных ссылок и узлов Tree-sitter.
    """

    def __init__(self):
        """
        Создаёт пустой набор объявлений для одной пары проходов.
        """
        self._files = {}

    def remember(self, file, source, count, definitions):
        """
        Сохраняет объявления definitions до привязки к первому графу.

        file и точные байты source определяют применимость. count учитывает
        все именованные узлы, включая те, что не попали в объявления.
        """
        # Как и при полном разборе, все типы файла используют один список импортов.
        usings = definitions[0]["usings"].copy() if definitions else []
        records = []
        for definition in definitions:
            methods = []
            for method in definition["methods"]:
                methods.append({
                    **method, "ast": _span(method["ast"]),
                    "modifiers": method["modifiers"].copy(),
                    "genericParameters": method["genericParameters"].copy(),
                    "parameters": [parameter.copy() for parameter in method["parameters"]],
                })
            records.append({
                **definition, "ast": _span(definition["ast"]), "methods": methods,
                "fields": definition["fields"].copy(), "properties": definition["properties"].copy(),
                "baseTypes": definition["baseTypes"].copy(), "typeParameters": definition["typeParameters"].copy(),
                "usings": usings,
            })
        self._files[file] = source, count, records

    def take(self, file, source, root, remaining):
        """
        Отдаёт число узлов и объявления file для точных байтов source и свежего AST root.

        При нехватке remaining возвращает только стоимость для отказа по бюджету.
        Несовпадение любого диапазона отменяет повторное использование всего файла.
        """
        entry = self._files.pop(file, None)
        if entry is None or entry[0] != source or root.has_error:
            return None
        _, count, records = entry
        if count > remaining:
            return count, []
        for definition in records:
            definition["ast"] = _locate(root, definition["ast"])
            if definition["ast"] is None:
                return None
            for method in definition["methods"]:
                method["ast"] = _locate(root, method["ast"])
                if method["ast"] is None:
                    return None
        return count, records
