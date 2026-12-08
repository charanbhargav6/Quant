//+------------------------------------------------------------------+
//|  CraveReplayEA.mq5  —  Universal CRAVE Signal-Replay EA          |
//|  Reads crave_replay.csv from MT5 Common Files and replays        |
//|  the trades tick-by-tick in Strategy Tester.                     |
//|  One compiled .ex5 works for ALL CRAVE Python strategies.        |
//|                                                                  |
//|  CSV format (header required):                                   |
//|  entry_time,exit_time,direction,volume,sl_price,tp_price,        |
//|       symbol,exit_reason                                         |
//|  Datetime format: YYYY.MM.DD HH:MM:SS                           |
//+------------------------------------------------------------------+
#property copyright "CRAVE Quant"
#property version   "1.00"
#property strict

//--- input params (shown in Strategy Tester settings)
input string   InpCsvFile   = "crave_replay.csv";   // CSV filename (Common\Files\)
input int      InpMaxSlipPt = 20;                    // Max slippage (points)
input bool     InpVerbose   = true;                  // Print trade events

//--- internal structures
struct CraveTrade
{
   datetime entry_time;
   datetime exit_time;
   int      direction;    // +1 BUY, -1 SELL
   double   volume;
   double   sl_price;
   double   tp_price;
   string   symbol;
   string   exit_reason;
   bool     entered;
   bool     closed;
   ulong    ticket;
   ulong    magic;
   datetime retry_after;
   int      retries;
};

CraveTrade g_trades[];
int        g_count      = 0;
bool       g_csv_ok     = false;
int        g_pending    = 0;
datetime   g_last_check = 0;

//+------------------------------------------------------------------+
//| Parse "YYYY.MM.DD HH:MM:SS" -> datetime                          |
//+------------------------------------------------------------------+
datetime ParseMT5Time(string s)
{
   string cleaned = s;
   StringTrimLeft(cleaned);
   StringTrimRight(cleaned);
   StringReplace(cleaned, "-", ".");
   return StringToTime(cleaned);
}

//+------------------------------------------------------------------+
//| Auto-detect supported order filling mode for chart symbol        |
//+------------------------------------------------------------------+
ENUM_ORDER_TYPE_FILLING GetFillingMode(string sym)
{
   long filling = SymbolInfoInteger(sym, SYMBOL_FILLING_MODE);
   if((filling & SYMBOL_FILLING_FOK) != 0) return ORDER_FILLING_FOK;
   if((filling & SYMBOL_FILLING_IOC) != 0) return ORDER_FILLING_IOC;
   return ORDER_FILLING_RETURN;
}

//+------------------------------------------------------------------+
//| Normalize volume to symbol min / max / step                      |
//+------------------------------------------------------------------+
double NormalizeVolume(string sym, double vol)
{
   double vmin  = SymbolInfoDouble(sym, SYMBOL_VOLUME_MIN);
   double vmax  = SymbolInfoDouble(sym, SYMBOL_VOLUME_MAX);
   double vstep = SymbolInfoDouble(sym, SYMBOL_VOLUME_STEP);
   if(vmin <= 0)  vmin = 0.01;
   if(vmax <= 0)  vmax = 100.0;
   if(vstep <= 0) vstep = 0.01;
   double v = MathMax(vmin, MathMin(vmax, vol));
   v = MathFloor(v / vstep + 1e-9) * vstep;
   return NormalizeDouble(MathMax(vmin, v), 2);
}

//+------------------------------------------------------------------+
//| Load and parse crave_replay.csv from Common\Files                |
//+------------------------------------------------------------------+
bool LoadCSV(string filename)
{
   int fh = FileOpen(filename, FILE_READ | FILE_CSV | FILE_COMMON | FILE_ANSI, ',');
   if(fh == INVALID_HANDLE)
   {
      Print("CraveReplayEA: Cannot open ", filename, " — Error ", GetLastError());
      return false;
   }

   // Skip header line
   if(!FileIsEnding(fh))
   {
      while(!FileIsLineEnding(fh) && !FileIsEnding(fh))
         FileReadString(fh);
   }

   ArrayResize(g_trades, 0);
   g_count = 0;

   while(!FileIsEnding(fh))
   {
      string entry_t = FileReadString(fh);
      StringTrimRight(entry_t); StringTrimLeft(entry_t);
      if(FileIsEnding(fh) && entry_t == "") break;

      string exit_t   = FileReadString(fh);
      string dir_s    = FileReadString(fh);
      string vol_s    = FileReadString(fh);
      string sl_s     = FileReadString(fh);
      string tp_s     = FileReadString(fh);
      string sym_s    = FileReadString(fh);
      string reason_s = FileReadString(fh);

      while(!FileIsLineEnding(fh) && !FileIsEnding(fh))
         FileReadString(fh);

      if(entry_t == "") continue;

      ArrayResize(g_trades, g_count + 1);
      g_trades[g_count].entry_time  = ParseMT5Time(entry_t);
      g_trades[g_count].exit_time   = ParseMT5Time(exit_t);
      g_trades[g_count].direction   = (StringFind(dir_s, "BUY") >= 0) ? +1 : -1;
      g_trades[g_count].volume      = StringToDouble(vol_s);
      g_trades[g_count].sl_price    = StringToDouble(sl_s);
      g_trades[g_count].tp_price    = StringToDouble(tp_s);
      g_trades[g_count].symbol      = sym_s;
      g_trades[g_count].exit_reason = reason_s;
      g_trades[g_count].entered     = false;
      g_trades[g_count].closed      = false;
      g_trades[g_count].ticket      = 0;
      g_trades[g_count].magic       = (ulong)(20250101 + g_count);
      g_trades[g_count].retry_after = 0;
      g_trades[g_count].retries     = 0;
      g_count++;
   }

   FileClose(fh);
   Print("CraveReplayEA: Loaded ", g_count, " trades from ", filename);
   return g_count > 0;
}

//+------------------------------------------------------------------+
//| Write summary result JSON to Common\Files\crave_replay_result.json|
//+------------------------------------------------------------------+
void WriteResultJSON()
{
   int entered = 0, closed_ok = 0;
   for(int i = 0; i < g_count; i++)
   {
      if(g_trades[i].entered) entered++;
      if(g_trades[i].closed)  closed_ok++;
   }

   string json = StringFormat(
      "{\"ea\":\"CraveReplayEA\",\"total_trades\":%d,\"entered\":%d,\"closed\":%d,\"symbol\":\"%s\",\"ts\":\"%s\"}",
      g_count, entered, closed_ok,
      Symbol(),
      TimeToString(TimeCurrent(), TIME_DATE | TIME_SECONDS)
   );

   int fh = FileOpen("crave_replay_result.json", FILE_WRITE | FILE_TXT | FILE_COMMON | FILE_ANSI);
   if(fh != INVALID_HANDLE)
   {
      FileWrite(fh, json);
      FileClose(fh);
   }
}

//+------------------------------------------------------------------+
//| EA initialisation                                                 |
//+------------------------------------------------------------------+
int OnInit()
{
   Print("CraveReplayEA v1.00 | chart=", Symbol(), " tf=", EnumToString(Period()));
   g_csv_ok = LoadCSV(InpCsvFile);
   if(!g_csv_ok)
   {
      Print("CraveReplayEA: No trades loaded — EA will idle.");
      return INIT_SUCCEEDED;
   }
   g_pending = g_count;
   return INIT_SUCCEEDED;
}

//+------------------------------------------------------------------+
//| Place a market order for trade i                                  |
//+------------------------------------------------------------------+
bool EnterTrade(int i)
{
   double vol = NormalizeVolume(Symbol(), g_trades[i].volume);
   if(vol <= 0.0)
   {
      Print("CraveReplayEA: Trade ", i, " volume=0, skipping");
      g_trades[i].entered = true;
      g_trades[i].closed  = true;
      g_pending--;
      return false;
   }

   int digits = (int)SymbolInfoInteger(Symbol(), SYMBOL_DIGITS);
   double sl = (g_trades[i].sl_price > 0) ? NormalizeDouble(g_trades[i].sl_price, digits) : 0.0;
   double tp = (g_trades[i].tp_price > 0) ? NormalizeDouble(g_trades[i].tp_price, digits) : 0.0;

   MqlTradeRequest req = {};
   MqlTradeResult  res = {};
   req.action       = TRADE_ACTION_DEAL;
   req.symbol       = Symbol();
   req.volume       = vol;
   req.type         = (g_trades[i].direction > 0) ? ORDER_TYPE_BUY : ORDER_TYPE_SELL;
   req.price        = (g_trades[i].direction > 0) ? SymbolInfoDouble(Symbol(), SYMBOL_ASK)
                                                  : SymbolInfoDouble(Symbol(), SYMBOL_BID);
   req.sl           = sl;
   req.tp           = tp;
   req.deviation    = (ulong)InpMaxSlipPt;
   req.magic        = g_trades[i].magic;
   req.comment      = "CRAVE#" + IntegerToString(i);
   req.type_filling = GetFillingMode(Symbol());

   bool ok = OrderSend(req, res);
   if(ok && (res.retcode == TRADE_RETCODE_DONE || res.retcode == TRADE_RETCODE_PLACED))
   {
      g_trades[i].ticket  = res.order;
      g_trades[i].entered = true;
      g_pending--;
      if(InpVerbose)
         Print("CraveReplayEA: ENTER ", (g_trades[i].direction > 0 ? "BUY" : "SELL"),
               " #", i, " vol=", vol, " sl=", sl, " tp=", tp,
               " ticket=", g_trades[i].ticket);
      return true;
   }

   Print("CraveReplayEA: Order FAILED trade ", i,
         " retcode=", res.retcode, " comment=", res.comment);
   // Retry transient market-closed / requote / timeout rejections instead of silently dropping
   if((res.retcode == 10018 || res.retcode == 10004 || res.retcode == 10021 || res.retcode == 10012)
      && g_trades[i].retries < 20)
   {
      g_trades[i].retries++;
      g_trades[i].retry_after = TimeCurrent() + 5;
      return false;
   }
   g_trades[i].entered = true;
   g_trades[i].closed  = true;
   g_pending--;
   return false;
}

//+------------------------------------------------------------------+
//| Close an open position for trade i                                |
//+------------------------------------------------------------------+
bool CloseTrade(int i)
{
   ulong target_magic = g_trades[i].magic;
   ulong pos_ticket   = 0;
   double pos_vol     = 0.0;
   long   pos_type    = 0;

   for(int p = PositionsTotal() - 1; p >= 0; p--)
   {
      ulong pt = PositionGetTicket(p);
      if(pt > 0 && PositionSelectByTicket(pt))
      {
         if(PositionGetString(POSITION_SYMBOL) == Symbol() &&
            (ulong)PositionGetInteger(POSITION_MAGIC) == target_magic)
         {
            pos_ticket = pt;
            pos_vol    = PositionGetDouble(POSITION_VOLUME);
            pos_type   = PositionGetInteger(POSITION_TYPE);
            break;
         }
      }
   }

   if(pos_ticket == 0)
   {
      g_trades[i].closed = true;
      if(InpVerbose)
         Print("CraveReplayEA: Trade ", i, " already closed (SL/TP).");
      return true;
   }

   MqlTradeRequest req = {};
   MqlTradeResult  res = {};
   req.action       = TRADE_ACTION_DEAL;
   req.symbol       = Symbol();
   req.position     = pos_ticket;
   req.volume       = pos_vol;
   req.type         = (pos_type == POSITION_TYPE_BUY) ? ORDER_TYPE_SELL : ORDER_TYPE_BUY;
   req.price        = (pos_type == POSITION_TYPE_BUY) ? SymbolInfoDouble(Symbol(), SYMBOL_BID)
                                                      : SymbolInfoDouble(Symbol(), SYMBOL_ASK);
   req.deviation    = (ulong)InpMaxSlipPt;
   req.magic        = target_magic;
   req.comment      = "CRAVE_CLOSE#" + IntegerToString(i);
   req.type_filling = GetFillingMode(Symbol());

   bool ok = OrderSend(req, res);
   if(ok && (res.retcode == TRADE_RETCODE_DONE || res.retcode == TRADE_RETCODE_PLACED))
   {
      g_trades[i].closed = true;
      if(InpVerbose)
         Print("CraveReplayEA: EXIT trade ", i, " reason=", g_trades[i].exit_reason,
               " pos=", pos_ticket);
      return true;
   }

   Print("CraveReplayEA: Close FAILED trade ", i,
         " retcode=", res.retcode, " comment=", res.comment, " — retrying");
   // Keep g_trades[i].closed = false so next open market tick closes it (never hold unclosed trades for months)
   g_trades[i].retry_after = TimeCurrent() + 5;
   return false;
}

//+------------------------------------------------------------------+
//| Tick handler — the core replay loop                               |
//+------------------------------------------------------------------+
void OnTick()
{
   if(!g_csv_ok || g_count == 0) return;

   datetime now = TimeCurrent();
   if(now == g_last_check) return;
   g_last_check = now;

   for(int i = 0; i < g_count; i++)
   {
      if(!g_trades[i].entered && now >= g_trades[i].entry_time && now >= g_trades[i].retry_after)
      {
         EnterTrade(i);
      }
      if(g_trades[i].entered && !g_trades[i].closed && now >= g_trades[i].exit_time && now >= g_trades[i].retry_after)
      {
         CloseTrade(i);
      }
   }
}

//+------------------------------------------------------------------+
//| EA deinit — write result JSON                                     |
//+------------------------------------------------------------------+
void OnDeinit(const int reason)
{
   WriteResultJSON();
   Print("CraveReplayEA: Done. entered=",
         g_count - g_pending, "/", g_count,
         " reason=", reason);
}
