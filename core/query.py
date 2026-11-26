import core.config as config
import core.constants as co
import core.tools as t
import numpy
import pyodbc
import pandas

USER = config.read_flag('sql_chatbot_user')
PASSWORD = config.read_encrypted_flag('sql_chatbot_password')
SERVER = 'chendb.cubwcay8e5cp.us-east-1.rds.amazonaws.com,8443'
DATABASE = 'production'
URI = f"mssql+pyodbc://{USER}:{PASSWORD}@{SERVER}/{DATABASE}?driver=ODBC+Driver+17+for+SQL+Server"

CONNECTION_STRING = (
    f"DRIVER={{ODBC Driver 17 for SQL Server}};"
    f"SERVER={SERVER};"
    f"DATABASE={DATABASE};"
    f"UID={USER};"
    f"PWD={PASSWORD};"
    f"Encrypt=yes;"
    f"TrustServerCertificate=yes;"
)


def fix_params(value):
    if pandas.isnull(value): return None
    if isinstance(value, (numpy.int32, numpy.int64)): return int(value)  # pylint: disable=undefined-variable
    if isinstance(value, (numpy.float32, numpy.float64)): return float(value)  # pylint: disable=undefined-variable
    if isinstance(value, (numpy.bool_, )): return int(value)  # pylint: disable=undefined-variable
    return value


def fix_all_params(params):
    if params is None:
        return params
    elif t.is_collection(params) and (len(params) > 0) and t.is_collection(params[0]):
        return [[fix_params(v) for v in values] for values in params]
    else:
        return [fix_params(value) for value in params]


def frame_query(sql, params=None, index=None):
    with pyodbc.connect(CONNECTION_STRING) as conn:
        dm = pandas.read_sql(sql, conn, params=params)
    if index is not None:
        dm.index = dm[index]
        del dm[index]
        assert dm.index.is_unique
    return dm

def column_names(table, lowercase=True, joined=False):
    colname = "lower(column_name)" if lowercase else "column_name"
    sql = f"select {colname} from information_schema.columns where table_name = '{table}' order by ordinal_position"
    columns = array_query(sql)
    if joined: return "[%s]" % ("],[".join(columns))
    return columns

def array_query(sql, params=None):
    params = fix_all_params(params)
    try:
        return [x[0] for x in list_query(sql, params=params)]
    except IndexError:
        return []

def list_query(sql, params=None):
    params = fix_all_params(params)
    try:
        with pyodbc.connect(CONNECTION_STRING) as conn:
            with conn.cursor() as cursor:
                cursor.execute(sql, params or [])
                return [tuple(x) for x in cursor.fetchall()]
    except pyodbc.Error:
        raise