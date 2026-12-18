"""Read the Mercadona input table as a draft without creating stock."""
from io import BytesIO
from zipfile import BadZipFile, ZipFile

from defusedxml.common import DefusedXmlException

from .cosmopak_excel import key, integer
from .receiving import required
from .workbook import MAX_FILE, ET, _shared_strings, _sheet_paths, sheet_rows, validate_archive


def read_table(content):
    if not 1 <= len(content) <= MAX_FILE:
        raise ValueError('Excel ausente ou demasiado grande.')
    try:
        with ZipFile(BytesIO(content)) as archive:
            validate_archive(archive)
            paths = _sheet_paths(archive)
            shared = _shared_strings(archive)
            matches = []
            for path in paths.values():
                source = sheet_rows(archive, path, shared)
                try:
                    first = next((values for _, values in source
                                  if any(value not in ('', None) for value in values)), [])
                    headings = [key(value) for value in first]
                    quantities = {'paletes', 'npaletes', 'nodepaletes', 'ndepaletes', 'paletespedidas', 'quantidade'}
                    indices = [index for index, value in enumerate(headings) if value in quantities]
                    if headings.count('destino') != 1 or headings.count('lote') != 1 or len(indices) != 1:
                        continue
                    dest, lot, qty = headings.index('destino'), headings.index('lote'), indices[0]
                    rows = []
                    for _, values in source:
                        fields = [values[index] if index < len(values) else None for index in (dest, lot, qty)]
                        if all(value in ('', None) for value in fields):
                            continue
                        destination, code, number = fields
                        if not isinstance(destination, str) or not isinstance(code, str):
                            raise ValueError('Destino e lote devem estar em células de texto.')
                        rows.append((required(code, 'Lote'), integer(number, positive=True),
                                     required(destination, 'Destino')))
                        if len(rows) > 20:
                            raise ValueError('A tabela excede as 20 linhas de uma preparação.')
                    matches.append(rows)
                finally:
                    source.close()
            if len(matches) != 1 or not matches[0]:
                raise ValueError('É necessária uma tabela com Destino, Lote e N.º de paletes.')
            return matches[0]
    except (BadZipFile, DefusedXmlException, ET.ParseError, KeyError, IndexError, OverflowError) as error:
        raise ValueError('Excel malformado; importação recusada.') from error
