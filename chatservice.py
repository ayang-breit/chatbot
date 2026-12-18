import ast
import datetime
import io
import json
import re
from typing import List, Literal, Optional, Set, Tuple

import pandas as pd
from flask import Flask, jsonify, request
from langchain.agents import create_agent
from langchain_anthropic import ChatAnthropic
from langchain_google_genai import ChatGoogleGenerativeAI
from langchain_community.agent_toolkits import SQLDatabaseToolkit
from langchain_community.utilities import SQLDatabase
from langchain_core.tools import Tool, tool
from langgraph.checkpoint.memory import MemorySaver
from pydantic import BaseModel, Field, field_validator

import core.config as config
import core.constants as co
import core.dropbox as dropbox
import core.query as query
import core.tools as t

app = Flask(__name__)
START_TIME = datetime.datetime.now()

# ---------------------------------------------------------------------------
# 1. Metric Catalog & AST Expression Validation
# ---------------------------------------------------------------------------

ALLOWED_AST_NODES = (
    ast.Expression, ast.BinOp, ast.UnaryOp, ast.Call, ast.keyword, ast.Name,
    ast.Constant, ast.Load, ast.Add, ast.Sub, ast.Mult, ast.Div, ast.Pow,
    ast.USub, ast.UAdd,
)
@t.memoize
def get_valid_metrics_and_functions() -> Tuple[Set[str], Set[str]]:
    metric_set, func_set = set(), set()
    for metric, notes, source in query.list_query("select lower(metric), notes, source from tblMetricIDs"):
        if source.lower()=='function':
            func_set.add(metric)
        else:
            metric_set.add(metric)
    return metric_set, func_set


@t.memoize
def format_metrics_for_prompt() -> str:
    regular, funcs = [], []
    for metric, notes, source in query.list_query("select lower(metric), notes, source from tblMetricIDs"):
        if source.lower()=='function':
            funcs.append(f"- {metric}(...): {notes}")
        else:
            regular.append(f"- {metric}: {notes}")

    return (
        "### Metrics (use as variables):\n"
        + "\n".join(sorted(regular))
        + "\n\n### Functions (callable on metrics or with empty parens):\n"
        + "\n".join(sorted(funcs))
    )


def validate_metric_expression(expr: str, valid_metrics: Set[str], valid_functions: Set[str]) -> str:
    """Ensure expression only contains safe math syntax and valid tblMetricIDs names."""
    try:
        tree = ast.parse(expr.strip().lower(), mode='eval')
    except SyntaxError as e:
        raise ValueError(f"Invalid expression syntax in '{expr}': {e}")

    for node in ast.walk(tree):
        if not isinstance(node, ALLOWED_AST_NODES):
            raise ValueError(f"Disallowed syntax '{type(node).__name__}' in expression '{expr}'.")

        if isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name) or node.func.id not in valid_functions:
                raise ValueError(f"Unknown or disallowed function in '{expr}'.")
        elif isinstance(node, ast.Name):
            if node.id not in valid_metrics and node.id not in valid_functions:
                raise ValueError(f"Unknown metric '{node.id}' in expression '{expr}'.")

    return expr


class BacktestRow(BaseModel):
    ticker: str = Field(..., description="Signal ticker, e.g. 'AAPL'")
    tickermetric: str = Field(..., description="Metric or expression used for open/close signals")
    open: str = Field(..., description="Threshold or metric expression to open a position")
    close: Optional[str] = Field(None, description="Threshold or metric expression to close a position")
    benchmark: Optional[str] = Field(None, description="Benchmark ticker for relative valuation/hedging")
    benchmarkmetric: Optional[str] = None
    tickermetric_open: Optional[str] = None
    benchmarkmetric_open: Optional[str] = None
    tickermetric_close: Optional[str] = None
    benchmarkmetric_close: Optional[str] = None
    tradeticker: Optional[str] = Field(None, description="Ticker to trade if different from signal ticker")
    hedge: Optional[str] = Field(None, description="Hedge ticker if different from benchmark")
    open_sign: Optional[Literal['<', '>']] = None
    close_sign: Optional[Literal['<', '>']] = None
    weight: float = Field(0.01, description="Target weight; positive for long, negative for short (e.g. 0.02 = 2%)")
    tradeid: Optional[str] = None
    lag: Optional[int] = None
    maxadv: Optional[float] = None
    nav: Optional[float] = None
    max_deviation: Optional[float] = None
    startdate: Optional[str] = Field(None, description="YYYY-MM-DD")
    enddate: Optional[str] = Field(None, description="YYYY-MM-DD")
    target_return: Optional[float] = None
    rel_target_return: Optional[float] = None
    stop_loss: Optional[float] = None
    rel_stop_loss: Optional[float] = None
    max_days: Optional[int] = None

    @field_validator(
        'tickermetric', 'benchmarkmetric',
        'tickermetric_open', 'benchmarkmetric_open',
        'tickermetric_close', 'benchmarkmetric_close',
        'open', 'close',
    )
    @classmethod
    def check_expression(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return v
        valid_metrics, valid_functions = get_valid_metrics_and_functions()
        return validate_metric_expression(str(v), valid_metrics, valid_functions)


class SubmitBacktestInput(BaseModel):
    backtest_name: str = Field(..., description="Short alphanumeric name for the backtest file")
    rows: List[BacktestRow] = Field(..., min_length=1, description="List of backtest rules/rows")



def sanitize_name(name: str) -> str:
    safe_name = re.sub(r'[^a-zA-Z0-9_\-]', '_', name).strip('_')
    if not safe_name:
        raise ValueError("Invalid backtest name.")
    return safe_name

@t.memoize
def backtest_config_columns():
    return query.column_names(co.BACKTEST_CONFIG_TABLE, lowercase=True)

@tool("SubmitBacktest", args_schema=SubmitBacktestInput)
def submit_backtest_tool(backtest_name: str, rows: List[BacktestRow]) -> str:
    """Validate a backtest configuration and upload the Excel config file to Dropbox for BacktestService."""
    safe_name = sanitize_name(backtest_name)
    filename = safe_name + co.EXCEL_EXTENSION
    dropbox_path = f"/Backtests/{filename}"

    df = pd.DataFrame([row.model_dump() for row in rows])
    valid_cols = backtest_config_columns()
    df = df.reindex(columns=[c for c in valid_cols if c in df.columns])

    buffer = io.BytesIO()
    with pd.ExcelWriter(buffer, engine='openpyxl') as writer:
        df.to_excel(writer, sheet_name=co.SHEET_NAME, index=False)
    buffer.seek(0)

    dropbox.write_dropbox_file(dropbox_path, buffer.getvalue())
    return (
        f"Uploaded '{filename}' ({len(df)} rule(s)) to Dropbox. "
        "BacktestService will automatically detect and run it shortly."
    )

@tool("GetBacktestStatus")
def get_backtest_status_tool(backtest_name: str) -> str:
    """Check whether a backtest is queued, running, or complete, and return summary stats if complete."""
    safe_name = sanitize_name(backtest_name)
    row = query.frame_query(
        f"select backtestid, runtime, completetime from {co.BACKTEST_TABLE} where backtest=?",
        params=(safe_name,),
    )
    if len(row) == 0:
        return f"No backtest named '{safe_name}' found in {co.BACKTEST_TABLE}."

    backtestid = int(row['backtestid'].iloc[0])
    runtime = row['runtime'].iloc[0]
    completetime = row['completetime'].iloc[0]

    if pd.isna(runtime):
        return f"Backtest '{safe_name}' (ID {backtestid}) is queued and waiting to start."
    if pd.isna(completetime):
        return f"Backtest '{safe_name}' (ID {backtestid}) is currently running (started at {runtime})."

    daily = query.frame_query(
        f"select top 1 date, contribution, drawdown, net, gross "
        f"from {co.BACKTEST_DAILY_TABLE} where backtestid=? order by date desc",
        params=(backtestid,),
    )
    if len(daily) == 0:
        return f"Backtest '{safe_name}' (ID {backtestid}) completed at {completetime}, but produced no trades."

    latest = daily.iloc[0]
    return (
        f"Backtest '{safe_name}' (ID {backtestid}) completed at {completetime}.\n"
        f"- Final Date: {latest['date']}\n"
        f"- Total Contribution: {latest['contribution']:.4%}\n"
        f"- Current Drawdown: {latest['drawdown']:.4%}\n"
        f"- Latest Net / Gross: {latest['net']:.2%} / {latest['gross']:.2%}"
    )


llm = ChatAnthropic(
    model="claude-opus-5-5",
    anthropic_api_key=config.read_encrypted_flag('claude_api_key')
)

table_descriptions = {
    "tblExposure_Daily_Booked_History": "Contains Daily PL and positions keyed by Ticker, PBR (Book), and Account Number",
    "tblMockExposure_Daily_Booked_History": "Holds data on Mock Books. Contains Daily PL and positions keyed by Ticker, PBR (Book), and Account Number",
    "tblAccounts": "Contains Account information. Maps Account Numbers to account names and custodians. Also shows GMV and AUM numbers",
    "History_tblAccounts": "Shows the historical account information",
    "tblFills": "Contains Fills (Executions). Shows Trades (Shares, PriceLocal, Commissions (in USD),  PriceUSD) by Ticker, PBR (Book), and Account Number. OMSID is the Trade ID generated by the OMS ",
    "tblMockFills": "Holds data on Mock Fills (Executions). Shows Trades (Shares, PriceLocal, Commissions (in USD),  PriceUSD) by Ticker, PBR (Book), and Account Number. OMSID is the Trade ID generated by the OMS ",
    "tblPositions": "Contains daily positions keyed by Ticker, PBR(Book), and Account Number",
    "tblPositions_Div": "Contains historical dividends for the portfolio",
    "tblMockPositions": "Holds data on daily positions keyed by Ticker, PBR(Book), and Account Number for the mock portfolio",
    "tblMockPositions_Div": "Holds data on historical dividends for the mock portfolio",
    "tblPositions_Price": "Contains historical prices which are used by tblPositions",
    "tblMarketData": "Contains current market data",
    "tblInputTrades": "Contains Trades the Portfolio Managers have inputted",
    "History_tblInputTrades": "Shows the historical trades portfolio managers have inputed",
    "tblMockInputTrades": "Contains Mock Trades the Portfolio Managers have inputted",
    "History_tblMockInputTrades": "Shows the historical mock trades portfolio managers have inputed",
    "tblOMS": "Contains Trades which have been sent to the OMS",
    "tblOMS_Allocations": "Contains the target allocations keyed by account number from tblOMS",
    "tblMockOMS": "Contains Mock Trades",
    "tblMockOMS_Allocations": "Contains the target allocations keyed by account number from tblMockOMS",
    "tblMetricIDs": "Contains information on what is in tblMetrics (floats), tblMetricsString (strings), and tblMetricsDate (Dates)",
    "tblMetrics": "This is a very large table. It contains daily estimates and market data for every ticker in our universe. MetricIDs are described in tblMetricIDs",
    "tblMetricsDate": "Contains daily estimates and market data for every ticker in our universe. This table stores the metrics which are dates. MetricIDs are described in tblMetricIDs",
    "tblMetricsString": "Contains daily estimates and market data for every ticker in our universe. This table stores the metrics which are strings. MetricIDs are described in tblMetricIDs",
    "tblTickers": "The security master. Contains groupings and identifiers for everything which is in the universe",
    "tblPBRs": "PBRs are Books that PMs can manage. This shows GMV and Net Targets. ",
    "tblMockPBRs": "PBRs are Books that PMs can manage. This shows GMV Targets for the mock portfolios. ",
    "tblPBR_Tickers": "Shows the tickers which are allowed in each PBR ",
    "tblMarketing_Company": "Shows the potential investors we have spoken to. ",
    "tblContacts": "Shows the contact information of our counterparties. Allocator roles are potential investors. Research roles are research coverage at banks. Sales roles are sales contacts at banks. ",
    "tblMarketing_Notes": "Shows the historical notes from meetings with investors we have spoken to. ",
    'tblIdeas': '''Shows ideas by analyst and date. The idea is tagged under Description. 
IC Meeting decisions are stored here. 
Market Beta predictions by analyst are stored under description - 'IC:Beta'. 
Market Sector (group) return predictions by analyst are stored under description - 'IC:SectorNet' ''',
    "tblGroupIDs": "Parent key for tblGroupConstituents ",
    "tblGroupConstituents": "Shows the constituents of every group defined in tblGroupConstituents. Uses startdate / enddate logic for membership",
}

db = SQLDatabase.from_uri(
    query.URI,
    custom_table_info=table_descriptions,
    include_tables=sorted(table_descriptions.keys()),
)

sql_toolkit = SQLDatabaseToolkit(db=db, llm=llm)
sql_tools = sql_toolkit.get_tools()

def _as_text(result) -> str:
    if isinstance(result, str):
        return result
    return json.dumps(result, default=str)

dropbox_read_tool = Tool(
    name="DropboxFileReader",
    func=lambda path: _as_text(dropbox.read_dropbox_file(path)),
    description="Useful for reading the contents of files stored in Dropbox. Input should be the file path."
)

dropbox_list_tool = Tool(
    name="DropboxFileList",
    func=lambda path: _as_text(dropbox.list_dropbox_directory(path)),
    description="Useful for listing contents of folders stored in Dropbox. Input should be the file path."
)

tools = [
    dropbox_read_tool,
    dropbox_list_tool,
    submit_backtest_tool,
    get_backtest_status_tool,
] + sql_tools


MODEL_CONFIGS = {
    "claude": lambda: ChatAnthropic(
        model="claude-opus-5-5",
        anthropic_api_key=config.read_encrypted_flag('claude_api_key')
    ),
    "gemini": lambda: ChatGoogleGenerativeAI(
        model="gemini-pro-latest",
        google_api_key=config.read_encrypted_flag('gemini_api_key')  # adjust key name if needed
    ),
}

memory = MemorySaver()
_agent_cache = {}

def get_agent(model_name: str):
    key = model_name.lower() if model_name else "claude"
    if key not in MODEL_CONFIGS:
        key = "claude"

    if key not in _agent_cache:
        llm = MODEL_CONFIGS[key]()
        sql_toolkit = SQLDatabaseToolkit(db=db, llm=llm)
        all_tools = [
            dropbox_read_tool,
            dropbox_list_tool,
            submit_backtest_tool,
            get_backtest_status_tool,
        ] + sql_toolkit.get_tools()
        _agent_cache[key] = create_agent(llm, all_tools, checkpointer=memory)

    return _agent_cache[key]


def build_system_prompt(analyst: Optional[str] = None) -> str:
    analyst_line = f"You are currently assisting analyst: {analyst}.\n" if analyst else ""
    return f"""You are a helpful quantitative assistant. {analyst_line}Use the tools provided to answer questions, query the database, read Dropbox files, and create or check backtests.

Backtesting Rules:
...
{format_metrics_for_prompt()}
"""

@app.route('/api/chat', methods=['POST'])
def chat():
    data = request.json
    user_message = data.get("message")
    session_id = data.get("session_id")
    analyst = data.get("analyst", "Unknown")
    model_name = data.get("model", "claude")

    if not user_message or not session_id:
        return jsonify({"error": "Message and session_id are required"}), 400

    try:
        agent = get_agent(model_name)
        thread_config = {"configurable": {"thread_id": session_id}}

        messages_payload = []
        if not memory.get(thread_config):
            messages_payload.append(("system", build_system_prompt(analyst)))

        messages_payload.append(("user", user_message))

        response = agent.invoke(
            {"messages": messages_payload},
            config=thread_config
        )

        raw_content = response["messages"][-1].content
        if isinstance(raw_content, list):
            final_answer = "".join([
                block.get("text", "")
                for block in raw_content
                if isinstance(block, dict) and block.get("type") == "text"
            ])
        else:
            final_answer = str(raw_content)

        return jsonify({"response": final_answer, "model": model_name})

    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route('/health')
def health():
    return jsonify({
        'status': 'ok',
        'start_time': START_TIME.isoformat()
    }), 200


if __name__ == '__main__':
    app.run(host='0.0.0.0', port=5000)