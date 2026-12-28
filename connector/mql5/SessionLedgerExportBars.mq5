//+------------------------------------------------------------------+
//|  SessionLedgerExportBars.mq5   (Session Ledger, B2 input export) |
//|                                                                  |
//|  READ-ONLY SCRIPT. Exports EURUSD M5 bars (BID-based, as MT5     |
//|  builds them) to a tab-separated CSV in MQL5\Files and writes a  |
//|  small .meta.json beside it. Run it ONCE on a separate chart.    |
//|  It never references CTrade, OrderSend or any trade call, uses   |
//|  no DLLs, and does not need "Algo Trading" to be switched on.    |
//|                                                                  |
//|  The UTC cutoff is captured the moment the script starts; any    |
//|  candle whose 5 minutes had not completed by then is excluded.   |
//+------------------------------------------------------------------+
#property copyright "Session Ledger"
#property version   "1.000"
#property script_show_inputs

input string   InpSymbol     = "EURUSD";                // exact broker symbol
input datetime InpFromServer = D'2026.11.16 00:00:00';  // first bar to request, BROKER SERVER clock
input string   InpOutDir     = "SessionLedgerExport";   // under MQL5\Files
input string   InpBaseName   = "eurusd-m5-bars";        // -> <base>.csv and <base>.meta.json

#define CANDLE_SECONDS 300

string IsoUtc(const datetime t)
  {
   string s = TimeToString(t, TIME_DATE | TIME_SECONDS);   // "2026.11.24 08:30:00"
   StringReplace(s, ".", "-");
   StringReplace(s, " ", "T");
   return s + "Z";
  }

string ServerStamp(const datetime t)
  {
   return TimeToString(t, TIME_DATE | TIME_SECONDS);       // broker server clock, as MT5 shows it
  }

bool WriteMeta(const string path, const string json)
  {
   int h = FileOpen(path, FILE_WRITE | FILE_TXT | FILE_ANSI);
   if(h == INVALID_HANDLE)
      return false;
   FileWriteString(h, json);
   FileClose(h);
   return true;
  }

void OnStart()
  {
   // ---- 1. capture the cutoff FIRST, before any history call ---------------------------
   datetime cutoffUtc    = TimeGMT();
   datetime serverNow    = TimeTradeServer();
   long     offRaw       = (long)serverNow - (long)cutoffUtc;
   long     offsetS      = (long)(MathRound(offRaw / 900.0) * 900.0);        // nearest 15 min
   datetime cutoffServer = (datetime)((long)cutoffUtc + offsetS);
   datetime lastOpen     = (datetime)((((long)cutoffServer - CANDLE_SECONDS) / CANDLE_SECONDS) * CANDLE_SECONDS);

   PrintFormat("SessionLedgerExportBars: cutoff UTC %s | server offset %d s | cutoff server %s | newest allowed bar open %s",
               IsoUtc(cutoffUtc), (int)offsetS, ServerStamp(cutoffServer), ServerStamp(lastOpen));

   string issues = "";
   bool   ok = true;

   if(!TerminalInfoInteger(TERMINAL_CONNECTED))
     { issues += "terminal not connected to the broker; "; ok = false; }
   if(offsetS != 7200)
      issues += StringFormat("server offset is %d s, not the declared 7200 s (replay will refuse or cross-check will fail); ", (int)offsetS);
   // Symbol diagnostics: error code captured IMMEDIATELY after the call, requested name shown in brackets.
   string notes = "";
   ResetLastError();
   bool selectResult = SymbolSelect(InpSymbol, true);
   int  selectErr    = GetLastError();
   bool isCustom     = false;
   bool existsResult = SymbolExist(InpSymbol, isCustom);
   long inMarketWatch = SymbolInfoInteger(InpSymbol, SYMBOL_SELECT);
   PrintFormat("SessionLedgerExportBars: symbol diag | requested=[%s] len=%d | chart _Symbol=[%s] len=%d | SymbolSelect=%s err=%d | SymbolExist=%s custom=%s | SYMBOL_SELECT=%d",
               InpSymbol, StringLen(InpSymbol), _Symbol, StringLen(_Symbol),
               selectResult ? "true" : "false", selectErr, existsResult ? "true" : "false", isCustom ? "true" : "false", (int)inMarketWatch);
   if(!selectResult)
     {
      if(existsResult && inMarketWatch != 0)
         notes += StringFormat("SymbolSelect returned false (err %d) although the symbol exists and is already in Market Watch; continued, history checks decide completeness; ", selectErr);
      else
        { issues += StringFormat("cannot select symbol [%s] (err %d, exists=%s, in Market Watch=%d); ", InpSymbol, selectErr, existsResult ? "yes" : "no", (int)inMarketWatch); ok = false; }
     }

   // ---- 2. load history (it may still be downloading) -----------------------------------
   MqlRates rates[];
   ArraySetAsSeries(rates, false);                      // oldest first
   int  copied = -1;
   bool synchronized = false;
   if(ok)
     {
      for(int attempt = 0; attempt < 30; attempt++)
        {
         copied = CopyRates(InpSymbol, PERIOD_M5, InpFromServer, lastOpen, rates);
         synchronized = (bool)SeriesInfoInteger(InpSymbol, PERIOD_M5, SERIES_SYNCHRONIZED);
         if(copied > 0 && synchronized)
            break;
         Sleep(500);
        }
      if(copied <= 0)
        { issues += StringFormat("CopyRates returned %d (err %d); ", copied, GetLastError()); ok = false; }
      else if(!synchronized)
         issues += "history series not reported as synchronized after 15 s; ";
     }

   // ---- 3. sanity checks on what we got -------------------------------------------------
   datetime firstOpen = 0, lastGot = 0;
   if(ok && copied > 0)
     {
      firstOpen = rates[0].time;
      lastGot   = rates[copied - 1].time;
      if(firstOpen > InpFromServer + 6 * 3600)
         issues += StringFormat("history starts at %s, later than requested %s (incomplete); ", ServerStamp(firstOpen), ServerStamp(InpFromServer));
      if(lastGot > lastOpen)
         issues += "newest bar is later than the cutoff allows; ";
      if(lastGot < lastOpen - 3600)
         issues += StringFormat("newest bar %s is over an hour older than the cutoff (history still loading?); ", ServerStamp(lastGot));
      for(int i = 1; i < copied; i++)
         if(rates[i].time <= rates[i - 1].time)
           { issues += "bar times are not strictly increasing; "; ok = false; break; }
     }

   // ---- 4. write the CSV (temp file, then rename) ---------------------------------------
   string csvName   = InpOutDir + "\\" + InpBaseName + ".csv";
   string tmpPath   = csvName + ".tmp";
   string metaName  = InpOutDir + "\\" + InpBaseName + ".meta.json";
   string resolved  = TerminalInfoString(TERMINAL_DATA_PATH) + "\\MQL5\\Files\\" + csvName;
   bool   written   = false;

   if(ok && copied > 0)
     {
      FolderCreate(InpOutDir);
      int digits = (int)SymbolInfoInteger(InpSymbol, SYMBOL_DIGITS);
      int h = FileOpen(tmpPath, FILE_WRITE | FILE_CSV | FILE_ANSI, '\t');
      if(h == INVALID_HANDLE)
        { issues += StringFormat("cannot open %s (err %d); ", tmpPath, GetLastError()); ok = false; }
      else
        {
         FileWrite(h, "<DATE>", "<TIME>", "<OPEN>", "<HIGH>", "<LOW>", "<CLOSE>", "<TICKVOL>", "<VOL>", "<SPREAD>");
         for(int i = 0; i < copied; i++)
            FileWrite(h,
                      TimeToString(rates[i].time, TIME_DATE),
                      TimeToString(rates[i].time, TIME_SECONDS),
                      DoubleToString(rates[i].open,  digits),
                      DoubleToString(rates[i].high,  digits),
                      DoubleToString(rates[i].low,   digits),
                      DoubleToString(rates[i].close, digits),
                      (string)rates[i].tick_volume,
                      (string)rates[i].real_volume,
                      (string)rates[i].spread);
         FileClose(h);
         string destinationPath = csvName;
         if(FileMove(tmpPath, 0, destinationPath, FILE_REWRITE))
            written = true;
         else
           { issues += StringFormat("rename to %s failed (err %d); ", destinationPath, GetLastError()); ok = false; }
        }
     }

   bool complete = (ok && written && issues == "");

   // ---- 5. meta file: the recorded cutoff the replay and journal snapshot must use ------
   string json = "{\n";
   json += "  \"kind\": \"mt5-bars-export\",\n";
   json += "  \"symbol\": \"" + InpSymbol + "\",\n";
   json += "  \"timeframe\": \"M5\",\n";
   json += "  \"price_basis\": \"bid\",\n";
   json += "  \"terminal_build\": " + (string)TerminalInfoInteger(TERMINAL_BUILD) + ",\n";
   json += "  \"requested_from_server\": \"" + ServerStamp(InpFromServer) + "\",\n";
   json += "  \"cutoff_utc\": \"" + IsoUtc(cutoffUtc) + "\",\n";
   json += "  \"server_utc_offset_s\": " + (string)offsetS + ",\n";
   json += "  \"cutoff_server\": \"" + ServerStamp(cutoffServer) + "\",\n";
   json += "  \"newest_allowed_bar_open_server\": \"" + ServerStamp(lastOpen) + "\",\n";
   json += "  \"bars\": " + (string)(written ? copied : 0) + ",\n";
   json += "  \"first_bar_open_server\": \"" + (written ? ServerStamp(firstOpen) : "") + "\",\n";
   json += "  \"last_bar_open_server\": \"" + (written ? ServerStamp(lastGot) : "") + "\",\n";
   json += "  \"series_synchronized\": " + (synchronized ? "true" : "false") + ",\n";
   json += "  \"complete\": " + (complete ? "true" : "false") + ",\n";
   json += "  \"issues\": \"" + issues + "\",\n";
   json += "  \"notes\": \"" + notes + "\",\n";
   json += "  \"requested_symbol\": \"[" + InpSymbol + "]\",\n";
   json += "  \"requested_symbol_len\": " + (string)StringLen(InpSymbol) + ",\n";
   json += "  \"chart_symbol\": \"[" + _Symbol + "]\",\n";
   json += "  \"symbol_select_result\": " + (selectResult ? "true" : "false") + ",\n";
   json += "  \"symbol_select_err\": " + (string)selectErr + ",\n";
   json += "  \"symbol_exists\": " + (existsResult ? "true" : "false") + ",\n";
   string csvJson = csvName;
   StringReplace(csvJson, "\\", "\\\\");                       // JSON needs the Windows path separator escaped
   json += "  \"csv_file\": \"" + csvJson + "\"\n";
   json += "}\n";
   bool metaOk = WriteMeta(metaName, json);

   PrintFormat("SessionLedgerExportBars: %s | bars=%d | first=%s | last=%s | cutoff UTC=%s | synchronized=%s | meta=%s",
               complete ? "COMPLETE" : "NOT COMPLETE", written ? copied : 0,
               written ? ServerStamp(firstOpen) : "-", written ? ServerStamp(lastGot) : "-",
               IsoUtc(cutoffUtc), synchronized ? "yes" : "no", metaOk ? "written" : "FAILED");
   PrintFormat("SessionLedgerExportBars: file %s", resolved);
   if(issues != "")
      PrintFormat("SessionLedgerExportBars: issues: %s", issues);
   if(notes != "")
      PrintFormat("SessionLedgerExportBars: notes: %s", notes);
   Comment(StringFormat("SessionLedgerExportBars: %s, %d bars, cutoff %s", complete ? "COMPLETE" : "NOT COMPLETE", written ? copied : 0, IsoUtc(cutoffUtc)));
  }
