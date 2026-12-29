"""
   main.py

   Copyright (C) 2024 - 2025 Marc Postema (mpostema09 -at- gmail.com)

   This program is free software; you can redistribute it and/or
   modify it under the terms of the GNU General Public License
   as published by the Free Software Foundation; either version 2
   of the License, or (at your option) any later version.

   This program is distributed in the hope that it will be useful,
   but WITHOUT ANY WARRANTY; without even the implied warranty of
   MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
   GNU General Public License for more details.

   You should have received a copy of the GNU General Public License
   along with this program; if not, write to the Free Software
   Foundation, Inc., 59 Temple Place - Suite 330, Boston, MA 02111-1307, USA.
   Or, point your browser to http://www.gnu.org/copyleft/gpl.html
"""

import sys
import random
import json
import csv
import time
import os
from datetime import datetime
from PySide6.QtCore import Qt, Slot, QIODevice, QTranslator, QEventLoop, QStandardPaths
from PySide6.QtWidgets import (QApplication, QMainWindow, QFileDialog, QMessageBox,
                               QDialog, QVBoxLayout, QLabel, QPushButton, QHBoxLayout,
                               QPlainTextEdit, QGroupBox, QGridLayout)
from PySide6.QtGui import QFont, QGuiApplication
from PySide6.QtCore import QTimer

from PyPSADiagGUI import PyPSADiagGUI
import FileLoader
from ParseDTC import ParseDTC
from DiagnosticCommunication import DiagnosticCommunication, ZoneWriteWorker, EngineRoutineWorker, ENGINE_ROUTINES
from SeedKeyAlgorithm import SeedKeyAlgorithm
from SerialPort import SerialPort
from FileConverter import FileConverter
from EcuZoneTreeView  import EcuZoneTreeView
from MessageDialog  import MessageDialog
from i18n import i18n
from DecodeCalUlpFile import DecodeCalUlpFile
from DiagnosticAdapter import DiagnosticAdapter
from EcuKeyBruteforce import BruteforceWorker

"""
  - Change GUI in: PyPSADiagGUI.py
  - Run with: python main.py
"""

# Transports that switch ECU with the ">tx:rx" line; the rest (ELM327, VCI)
# ignore it and are addressed by configure(). Negative test, so an unknown
# transport gets configure() - the safe side.
ADDRESSED_BY_SELECT_LINE = ("SerialPort", "WebSocketClientTransport")


def addressedBySelectLine(serialController) -> bool:
    transport = getattr(serialController, "transport", serialController)
    names = {cls.__name__ for cls in type(transport).__mro__}
    return bool(names.intersection(ADDRESSED_BY_SELECT_LINE))


class VisioparkCalibrationDialog(QDialog):
    """Dialog for Visiopark dynamic camera calibration with status polling."""

    STATUS_MESSAGES = {
        "0101": "Waiting for white lines to be visible...",
        "0102": "Get out of parking spot (max 5km/h)...",
        "0103": "Get back in parking spot (max 5km/h)...",
    }

    def __init__(self, udsCommunication, writeToOutputView, parent=None):
        super().__init__(parent)
        self.udsCommunication = udsCommunication
        self.writeToOutputView = writeToOutputView
        self.setWindowTitle("Visiopark Calibration")
        self.setMinimumWidth(400)
        self.setModal(True)

        # Layout
        layout = QVBoxLayout(self)

        self.statusLabel = QLabel("Calibration started. Polling ECU...")
        self.statusLabel.setWordWrap(True)
        self.statusLabel.setStyleSheet("font-size: 14px; padding: 10px;")
        layout.addWidget(self.statusLabel)

        self.stepLabel = QLabel("")
        self.stepLabel.setStyleSheet("font-size: 11px; color: gray; padding: 0 10px;")
        layout.addWidget(self.stepLabel)

        # Buttons
        btnLayout = QHBoxLayout()
        btnLayout.addStretch()
        self.cancelBtn = QPushButton("Cancel")
        self.cancelBtn.clicked.connect(self.onCancel)
        btnLayout.addWidget(self.cancelBtn)
        layout.addLayout(btnLayout)

        # Polling timer — every 1 second
        self.pollTimer = QTimer(self)
        self.pollTimer.timeout.connect(self.pollStatus)
        self.pollTimer.start(1000)

    def pollStatus(self):
        """Send 3103DF0C and interpret response."""
        receiveData = self.udsCommunication.writeECUCommand("3103DF0C")

        if receiveData == "Timeout" or len(receiveData) < 12:
            self.stepLabel.setText("Response: " + receiveData)
            return

        # Expected: 7103DF0C + status (2 bytes = 4 hex chars)
        if receiveData[:8] != "7103DF0C":
            self.stepLabel.setText("Unexpected: " + receiveData)
            return

        status = receiveData[8:12]
        statusByte1 = receiveData[8:10]
        statusCode = receiveData[8:12]

        self.stepLabel.setText("Status: " + receiveData)

        # Check known status codes
        if statusCode in self.STATUS_MESSAGES:
            self.statusLabel.setText(self.STATUS_MESSAGES[statusCode])
            self.writeToOutputView("[Visiopark] " + self.STATUS_MESSAGES[statusCode])

        elif statusByte1 == "02":
            # Procedure completed (7103DF0C02XX)
            self.pollTimer.stop()
            msg = "Visiopark calibration completed successfully!"
            self.statusLabel.setText(msg)
            self.statusLabel.setStyleSheet("font-size: 14px; padding: 10px; color: green;")
            self.writeToOutputView("[Visiopark] " + msg)
            self.cancelBtn.setText("Close")

        elif statusByte1 == "03":
            # Procedure failed (7103DF0C03XX)
            self.pollTimer.stop()
            msg = "Visiopark calibration failed."
            self.statusLabel.setText(msg)
            self.statusLabel.setStyleSheet("font-size: 14px; padding: 10px; color: red;")
            self.writeToOutputView("[Visiopark] " + msg)
            self.cancelBtn.setText("Close")

    def onCancel(self):
        self.pollTimer.stop()
        if self.cancelBtn.text() == "Cancel":
            self.writeToOutputView("[Visiopark] Calibration cancelled by user.")
        self.accept()


class EcuKeyBruteforceDialog(QDialog):
    """Dialog: equivalence-class brute-force search for the 16-bit ECU key."""

    def __init__(self, serialController, tx_id, rx_id, protocol, writeToOutputView, parent=None):
        super().__init__(parent)
        self.serialController = serialController
        self.tx_id = tx_id
        self.rx_id = rx_id
        self.protocol = protocol
        self.writeToOutputView = writeToOutputView
        self.worker = None
        self.confirmed_keys = []

        self.setWindowTitle("Bruteforce ECU Key")
        self.setMinimumSize(640, 520)

        layout = QVBoxLayout(self)

        # Target line
        sa_level_text = "SA Level 2" if not protocol.startswith("kwp") else "SA Level (KWP)"
        targetLabel = QLabel(f"<b>Target:</b> {tx_id}:{rx_id}  ({protocol}, {sa_level_text})")
        targetLabel.setStyleSheet("padding: 6px;")
        layout.addWidget(targetLabel)

        # Status block
        statusBox = QGroupBox("Status")
        statusGrid = QGridLayout()
        self.candidatesLabel = QLabel("65536")
        self.roundLabel = QLabel("0")
        self.rateLabel = QLabel("--")
        self.elapsedLabel = QLabel("0s")
        self.confirmedLabel = QLabel("0")
        self.resultLabel = QLabel("")
        self.resultLabel.setWordWrap(True)
        self.resultLabel.setStyleSheet("font-size: 13px; padding: 4px;")
        statusGrid.addWidget(QLabel("Candidates:"), 0, 0); statusGrid.addWidget(self.candidatesLabel, 0, 1)
        statusGrid.addWidget(QLabel("Round:"),       0, 2); statusGrid.addWidget(self.roundLabel,      0, 3)
        statusGrid.addWidget(QLabel("Rate:"),        0, 4); statusGrid.addWidget(self.rateLabel,       0, 5)
        statusGrid.addWidget(QLabel("Elapsed:"),     1, 0); statusGrid.addWidget(self.elapsedLabel,    1, 1)
        statusGrid.addWidget(QLabel("Confirmed:"),   1, 2); statusGrid.addWidget(self.confirmedLabel,  1, 3)
        statusGrid.addWidget(self.resultLabel,       2, 0, 1, 6)
        statusBox.setLayout(statusGrid)
        layout.addWidget(statusBox)

        # Log block
        self.logEdit = QPlainTextEdit()
        self.logEdit.setReadOnly(True)
        mono = QFont("Consolas")
        mono.setStyleHint(QFont.Monospace)
        mono.setPointSize(9)
        self.logEdit.setFont(mono)
        layout.addWidget(self.logEdit, 1)

        # Buttons
        btnLayout = QHBoxLayout()
        btnLayout.addStretch()
        self.startBtn = QPushButton("Start")
        self.startBtn.clicked.connect(self.onStart)
        self.stopBtn = QPushButton("Stop")
        self.stopBtn.setEnabled(False)
        self.stopBtn.clicked.connect(self.onStop)
        self.closeBtn = QPushButton("Close")
        self.closeBtn.clicked.connect(self.onClose)
        btnLayout.addWidget(self.startBtn)
        btnLayout.addWidget(self.stopBtn)
        btnLayout.addWidget(self.closeBtn)
        layout.addLayout(btnLayout)

    @Slot()
    def onStart(self):
        self.logEdit.clear()
        self.resultLabel.setText("")
        self.resultLabel.setStyleSheet("font-size: 13px; padding: 4px;")
        self.confirmed_keys = []
        self.worker = BruteforceWorker(
            self.serialController, self.tx_id, self.rx_id, self.protocol, self
        )
        self.worker.logSignal.connect(self.onLog)
        self.worker.progressSignal.connect(self.onProgress)
        self.worker.doneSignal.connect(self.onDone)
        self.startBtn.setEnabled(False)
        self.stopBtn.setEnabled(True)
        self.closeBtn.setEnabled(False)
        self.worker.start()

    @Slot()
    def onStop(self):
        if self.worker is not None:
            self.worker.stop()
            self.stopBtn.setEnabled(False)
            self.appendLog("\n!! Stopping... waiting for graceful exit ...")

    @Slot()
    def onClose(self):
        if self.worker is not None and self.worker.isRunning():
            ret = QMessageBox.question(
                self, "Bruteforce running",
                "A bruteforce is in progress. Stop and close?",
                QMessageBox.Yes | QMessageBox.No
            )
            if ret != QMessageBox.Yes:
                return
            self.worker.stop()
            self.worker.wait(5000)
        self.accept()

    @Slot(str)
    def onLog(self, msg: str):
        self.appendLog(msg)
        # Mirror everything to PyPSADiag main output too — useful when dialog is closed
        self.writeToOutputView("[Bruteforce] " + msg)

    def appendLog(self, msg: str):
        self.logEdit.appendPlainText(msg)
        sb = self.logEdit.verticalScrollBar()
        sb.setValue(sb.maximum())

    @Slot(int, int, float, float, int, int)
    def onProgress(self, rounds, candidates, rate, elapsed, hits, confirmed):
        self.candidatesLabel.setText(str(candidates))
        self.roundLabel.setText(str(rounds))
        self.rateLabel.setText(f"{rate:.1f} rnd/s")
        self.elapsedLabel.setText(self._fmt_secs(elapsed))
        self.confirmedLabel.setText(str(confirmed))

    @Slot(list)
    def onDone(self, confirmed: list):
        self.confirmed_keys = confirmed
        self.startBtn.setEnabled(True)
        self.stopBtn.setEnabled(False)
        self.closeBtn.setEnabled(True)
        if confirmed:
            keys_text = ", ".join(f"{k:04X}" for k in confirmed)
            self.resultLabel.setText(f"FOUND KEY: {keys_text}")
            self.resultLabel.setStyleSheet(
                "font-size: 14px; padding: 4px; color: green; font-weight: bold;"
            )
            # Copy to clipboard for convenience
            try:
                QGuiApplication.clipboard().setText(keys_text)
                self.appendLog(f"\n   (copied to clipboard: {keys_text})")
            except Exception:
                pass
            self.writeToOutputView(f"[Bruteforce] FOUND KEY: {keys_text}")
        else:
            self.resultLabel.setText("No KEY found")
            self.resultLabel.setStyleSheet(
                "font-size: 14px; padding: 4px; color: gray;"
            )

    @staticmethod
    def _fmt_secs(s: float) -> str:
        s = int(s)
        if s < 60:
            return f"{s}s"
        m, s = divmod(s, 60)
        if m < 60:
            return f"{m}m {s}s"
        h, m = divmod(m, 60)
        return f"{h}h {m}m {s}s"


class MainWindow(QMainWindow):
    ui = PyPSADiagGUI()
    ecuObjectList = {}
    diagtool_type = "serial"
    simulation = False
    scan = False
    flashEnable = False
    stream = None
    csvWriter = None
    app: QApplication

    def __init__(self, app: QApplication):
        super(MainWindow, self).__init__()
        self.app = app
        self.lang_code = "en"
        self.lang = False
        if len(sys.argv) >= 2:
            for arg in sys.argv:
                if arg == "--lang":
                    self.lang = True
                elif self.lang:
                    self.lang = False
                    self.lang_code = str(arg)
                elif arg == "--simu":
                    self.simulation = True
                elif arg == "--scan":
                    self.scan = True
                elif arg == "--flash":
                    self.flashEnable = True
                elif arg == "--checkcalc":
                    calc = SeedKeyAlgorithm()
                    calc.testCalculations()
                    sys.exit(1)
                elif arg == "--help":
                    print("Use --simu      For simulation")
                    print("Use --lang nl   For NL translation")
                    print("Use --flash     Enable flash option (Work In Progress: use at your own risk!!)")
                    sys.exit(1)

        self.addTranslators()

        self.ui.setupGUI(app, self, self.scan, self.lang_code)

        # Disable Sync Zone files with github (Still Work In Progress)
        self.ui.syncZoneFiles.setVisible(False)

        # Disable flash when not explicit enabled at startup (Still Work In Progress use at your own risk)
        if self.flashEnable == False:
            self.ui.flashEcu.setVisible(False)

        # Connect button signals to slots
        self.ui.sendCommand.clicked.connect(self.sendCommand)
        self.ui.openCSVFile.clicked.connect(self.openCSVFile)
        self.ui.saveCSVFile.clicked.connect(self.saveCSVFile)
        self.ui.openZoneFile.clicked.connect(self.openZoneFile)
        self.ui.readZone.clicked.connect(self.readZone)
        self.ui.writeZone.clicked.connect(self.writeZone)
        self.ui.flashEcu.clicked.connect(self.flashEcu)
        self.ui.rebootEcu.clicked.connect(self.rebootEcu)
        self.ui.readEcuFaults.clicked.connect(self.readEcuFaults)
        self.ui.clearEcuFaults.clicked.connect(self.clearEcuFaults)
        self.ui.SearchConnectPort.clicked.connect(self.searchConnectPort)
        self.ui.ConnectPort.clicked.connect(self.connectPort)
        self.ui.DisconnectPort.clicked.connect(self.disconnectPort)
        self.ui.disableEcoMode.clicked.connect(self.disableEcoMode)
        self.ui.disableEcoModeAction.triggered.connect(self.disableEcoMode)
        for key, action in self.ui.engineRoutineActions.items():
            action.triggered.connect(lambda checked=False, routine=key: self.startEngineRoutine(routine))
        self.ui.visioparkCalibrationAction.triggered.connect(self.visioparkCalibration)
        self.ui.bruteforceKeyAction.triggered.connect(self.bruteforceKey)
        self.ui.canFrameSnifferAction.triggered.connect(self.openCanFrameSniffer)
        self.ui.hideNoResponseZone.stateChanged.connect(self.hideNoResponseZones)

        # Connect Other/General signals to slots
        self.ui.command.returnPressed.connect(self.sendCommand)
        self.ui.searchZoneLineEdit.textChanged.connect(self.searchZones)
        self.ui.diagtoolTypeComboBox.currentIndexChanged.connect(self.changeDiagtoolType)
        self.ui.languageActionGroup.triggered.connect(self.changeLanguage)

        # Setup serial controller and Search for Ports
        self.serialController = DiagnosticAdapter(logger=self.writeToOutputView, mode="serial", simulation=self.simulation)
        self.searchConnectPort()

        # Set initial button states
        self.ui.DisconnectPort.setEnabled(False)
        self.ui.readZone.setEnabled(False)
        self.ui.writeZone.setEnabled(False)
        self.ui.flashEcu.setEnabled(False)
        self.ui.rebootEcu.setEnabled(False)
        self.ui.clearEcuFaults.setEnabled(False)
        self.ui.readEcuFaults.setEnabled(False)
        self.ui.commandsMenu.setEnabled(False)
        self.ui.disableEcoMode.setEnabled(False)
        self.ui.disableEcoModeAction.setEnabled(False)
        self.ui.visioparkCalibrationAction.setEnabled(False)
        self.ui.bruteforceKeyAction.setEnabled(False)
        self.ui.canFrameSnifferAction.setEnabled(False)
        self.ui.virginWriteZone.setCheckState(Qt.Unchecked)
        self.ui.writeSecureTraceability.setCheckState(Qt.Checked)
#        self.ui.useSketchSeedGenerator.setCheckState(Qt.Unchecked)

        self.setupCommunication()

        # Open CSV reader, load file with method "enable(path)"
        self.fileLoaderThread = FileLoader.FileLoaderThread()
        self.fileLoaderThread.newRowSignal.connect(self.csvReadCallback)

    def setupCommunication(self):
        # UDS
        self.udsCommunication = DiagnosticCommunication(self.serialController, "uds")
        self.udsCommunication.receivedPacketSignal.connect(self.serialPacketReceiverCallback)
        self.udsCommunication.outputToTextEditSignal.connect(self.outputToTextEditCallback)
        self.udsCommunication.updateZoneDataSignal.connect(self.updateZoneDataback)
        self.udsCommunication.readZoneListDoneSignal.connect(self.readZoneListDoneCallback)

        # KWP_IS
        self.kwpisCommunication = DiagnosticCommunication(self.serialController, "kwp_is")
        self.kwpisCommunication.receivedPacketSignal.connect(self.serialPacketReceiverCallback)
        self.kwpisCommunication.outputToTextEditSignal.connect(self.outputToTextEditCallback)
        self.kwpisCommunication.updateZoneDataSignal.connect(self.updateZoneDataback)
        self.kwpisCommunication.readZoneListDoneSignal.connect(self.readZoneListDoneCallback)

        # KWP_HAB
        self.kwphabCommunication = DiagnosticCommunication(self.serialController, "kwp_hab")
        self.kwphabCommunication.receivedPacketSignal.connect(self.serialPacketReceiverCallback)
        self.kwphabCommunication.outputToTextEditSignal.connect(self.outputToTextEditCallback)
        self.kwphabCommunication.updateZoneDataSignal.connect(self.updateZoneDataback)
        self.kwphabCommunication.readZoneListDoneSignal.connect(self.readZoneListDoneCallback)

    def addTranslators(self):
        self.translator = QTranslator()
        self.loadTranslator()
        QApplication.instance().installTranslator(self.translator)

    def changeLanguage(self, action):
        # Action data returns variant [code, language, iconPath]
        lang_code = action.data()[0]
        if lang_code:
            self.lang_code = lang_code

        self.loadTranslator()
        self.ui.translateGUI()
        if self.ecuObjectList is not None and not (isinstance(self.ecuObjectList, dict) and len(self.ecuObjectList) == 0):
            self.updateEcuZonesAndKeys(self.ecuObjectList)
        self.updateEcuTxRxLabel()

    def changeDiagtoolType(self, index):
        self.diagtool_type = self.ui.diagtoolTypeComboBox.itemData(index)
        if self.diagtool_type.lower() == "serial" or self.diagtool_type.lower() == "bluetooth":
            # Arduino and Bluetooth both use COM port selection
            self.ui.portNameComboBox.setEnabled(True)
            self.ui.SearchConnectPort.setEnabled(True)
            self.ui.portNameComboBox.setVisible(True)
            self.ui.canPinsComboBox.setVisible(False)
            self.ui.wsIpInput.setVisible(False)
            if self.ui.portNameComboBox.count() > 0:
                self.ui.ConnectPort.setEnabled(True)
            else:
                self.ui.ConnectPort.setEnabled(False)
        elif self.diagtool_type.lower() == "vci":
            # VCI mode - no COM port needed, show CAN pins
            self.ui.portNameComboBox.setEnabled(False)
            self.ui.SearchConnectPort.setEnabled(False)
            self.ui.canPinsComboBox.setVisible(True)
            self.ui.wsIpInput.setVisible(False)
            self.ui.ConnectPort.setEnabled(True)
        elif self.diagtool_type.lower() == "websocket":
            # Websocket mode - no COM port needed, show IP input
            self.ui.portNameComboBox.setEnabled(False)
            self.ui.SearchConnectPort.setEnabled(False)
            self.ui.canPinsComboBox.setVisible(False)
            self.ui.portNameComboBox.setVisible(False)
            self.ui.wsIpInput.setVisible(True)
            self.ui.ConnectPort.setEnabled(True)

    def loadTranslator(self):
        qm_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "i18n", "translations", f"PyPSADiag_{self.lang_code}.qm")
        self.translator.load(qm_path)

    # Update ECU Combobox and Zone Tree view with "new" Zone file
    def updateEcuZonesAndKeys(self, ecuObjectList: dict):
        self._resetCSVSnapshot()
        # Update ECU Zone ComboBox
        self.ui.ecuComboBox.clear()
        name = ecuObjectList["name"]
        self.ui.ecuComboBox.addItem(name)
        if "zones" in ecuObjectList:
            zoneObjectList = ecuObjectList["zones"]
            # Update ECU Key ComboBox
            self.ui.ecuKeyComboBox.clear()
            keyType = ecuObjectList["key_type"]
            if keyType == "single":
                key = str(ecuObjectList["keys"])
                item = name + " - " + key
                self.ui.ecuKeyComboBox.addItem(item, key)
            elif keyType == "multi":
                for keyItem in ecuObjectList["keys"]:
                    key = str(ecuObjectList["keys"][keyItem])
                    item = str(keyItem) + " - " + key
                    self.ui.ecuKeyComboBox.addItem(item, key)
        elif "ecu" in ecuObjectList:
            zoneObjectList = ecuObjectList["ecu"]
        else:
            self.writeToOutputView(i18n().tr("Not correct JSON file"))
            return;

        for zoneObject in zoneObjectList:
            self.ui.ecuComboBox.addItem(str(zoneObject))

        self.ui.treeView.updateView(ecuObjectList)

    def updateEcuTxRxLabel(self):
        txId = "-"
        rxId = "-"
        protocol = "-"
        if isinstance(self.ecuObjectList, dict) and len(self.ecuObjectList) > 0:
            txId = self.ecuObjectList.get("tx_id", "-")
            rxId = self.ecuObjectList.get("rx_id", "-")
            protocol = self.ecuObjectList.get("protocol", "-")

        self.ui.setEcuTxRxText(txId, rxId, protocol)

    def writeToOutputView(self, text: str):
        self.ui.output.append(str(datetime.now()) + " --|  " + text)
        self.ui.output.viewport().repaint()

    def configureCommunication(self):
        if self.serialController.isOpen():
            bus = self.ui.canPinsComboBox.currentData() or "DIAG"
            success = self.serialController.configure(
                self.ecuObjectList.get("tx_id", ""),
                self.ecuObjectList.get("rx_id", ""),
                self.ecuObjectList.get("protocol", ""),
                bus=bus
            )
            ecuName = self.ecuObjectList.get("name", "")

            if not success:
                if ecuName != "":
                    self.writeToOutputView("Diag tool configuration failed for ECU: " + ecuName)
                else:
                    self.writeToOutputView("Diag tool configuration failed")
            else:
                if ecuName != "":
                    self.writeToOutputView("Diag tool configuration successful for ECU: " + ecuName)
                else:
                    self.writeToOutputView("Diag tool configuration successful")
                return True
        else:
            self.writeToOutputView(i18n().tr("Port not open!"))

        return False

    @Slot()
    def searchConnectPort(self):
        self.serialController.fillPortNameCombobox(self.ui.portNameComboBox)
        if self.ui.portNameComboBox.count() > 0:
            self.ui.ConnectPort.setEnabled(True)
        else:
            self.ui.ConnectPort.setEnabled(False)

    @Slot()
    def connectPort(self):
        self.serialController = DiagnosticAdapter(logger=self.writeToOutputView, mode=self.diagtool_type, simulation=self.simulation, ipAddress=self.ui.wsIpInput.text())
        self.setupCommunication()

        # Set begin connecting button states
        self.ui.ConnectPort.setEnabled(False)
        self.ui.DisconnectPort.setEnabled(False)

        # TODO: Make this more elegant
        # Give time to Close Dialog and Repaint
        QApplication.processEvents(QEventLoop.AllEvents, 1000)

        portName = self.ui.portNameComboBox.currentData() or self.ui.portNameComboBox.currentText()
        error = self.serialController.open(portName, 115200)
        if error == "":
            success = self.configureCommunication()

            if not success:
                self.serialController.close()
                self.ui.ConnectPort.setEnabled(True)
                return

            # Set button states
            self.ui.diagtoolTypeComboBox.setEnabled(False)
            self.ui.canPinsComboBox.setEnabled(False)
            self.ui.portNameComboBox.setEnabled(False)
            self.ui.SearchConnectPort.setEnabled(False)
            self.ui.ConnectPort.setEnabled(False)
            self.ui.wsIpInput.setEnabled(False)
            self.ui.DisconnectPort.setEnabled(True)
            self.ui.commandsMenu.setEnabled(True)
            self.ui.disableEcoMode.setEnabled(True)
            self.ui.disableEcoModeAction.setEnabled(True)
            self.ui.visioparkCalibrationAction.setEnabled(True)
            self.ui.bruteforceKeyAction.setEnabled(True)
            self.ui.canFrameSnifferAction.setEnabled(True)

            if isinstance(self.ecuObjectList, dict) and len(self.ecuObjectList) > 0:
                self.setEcuCommandsState(True)

        else:
            self.ui.ConnectPort.setEnabled(True)
            self.writeToOutputView(error)

    @Slot()
    def disconnectPort(self):
        self._closeReadCSV()
        self.serialController.close()
        self.ui.diagtoolTypeComboBox.setEnabled(True)
        self.ui.canPinsComboBox.setEnabled(True)
        self.ui.portNameComboBox.setEnabled(True)
        self.ui.SearchConnectPort.setEnabled(True)
        self.ui.ConnectPort.setEnabled(True)
        self.ui.wsIpInput.setEnabled(True)
        self.ui.DisconnectPort.setEnabled(False)
        self.ui.disableEcoMode.setEnabled(False)
        self.ui.disableEcoModeAction.setEnabled(False)

        self.setEcuCommandsState(False)
#        self.ui.useSketchSeedGenerator.setCheckState(Qt.Unchecked)
#        self.ui.useSketchSeedGenerator.setEnabled(True)

    def setEcuCommandsState(self, enabled):
        self.ui.readZone.setEnabled(enabled)
        self.ui.writeZone.setEnabled(enabled)
        self.ui.flashEcu.setEnabled(enabled)
        self.ui.clearEcuFaults.setEnabled(enabled)
        self.ui.readEcuFaults.setEnabled(enabled)
        self.ui.rebootEcu.setEnabled(enabled)
        self.ui.commandsMenu.setEnabled(enabled)
        # disableEcoMode is deliberately not here: it needs an open port, not a
        # loaded zone file. connectPort()/disconnectPort() drive it.
        self.ui.visioparkCalibrationAction.setEnabled(enabled)
        self.ui.bruteforceKeyAction.setEnabled(enabled)
        self.ui.canFrameSnifferAction.setEnabled(enabled)

    @Slot()
    def hideNoResponseZones(self, state):
        self.ui.treeView.hideNoResponseZones(state == 2)

    @Slot(str)
    def searchZones(self, text):
        self.ui.treeView.filterZones(text)

    @Slot()
    def sendCommand(self):
        if self.serialController.isOpen():
            cmd = self.ui.command.text()
            self.ui.command.clear()
            self.writeToOutputView(cmd)
            self.receiveData = self.serialController.sendReceive(cmd)
            self.writeToOutputView(self.receiveData)
        else:
            self.writeToOutputView(i18n().tr("Port not open!"))

    def _closeReadCSV(self):
        if self.stream is not None:
            self.stream.close()
        self.stream = None
        self.csvWriter = None

    def _resetCSVSnapshot(self):
        self._closeReadCSV()
        self._csvRows = None
        self._csvBaseline = {}
        self._csvPendingBaseline = set()

    def _csvViewValues(self):
        return {row[0].upper(): row[1]
                for tab in self.ui.treeView.getValuesAsCSV() for row in tab}

    def _rememberCSVRow(self, row):
        if getattr(self, "_csvRows", None) is None:
            self._csvRows = []
            self._csvBaseline = {}
        self._csvRows.append(list(row))
        if len(row) >= 2:
            zone = row[0].upper()
            self._csvBaseline[zone] = self._csvViewValues().get(zone)

    def _rowsForCSVExport(self):
        # The read packets are the authoritative order, descriptions and errors.
        # Widgets are only an overlay for values actually changed in the editor.
        current = self._csvViewValues()
        source = getattr(self, "_csvRows", None)
        if source is None:
            view_rows = {r[0].upper(): r for tab in self.ui.treeView.getValuesAsCSV() for r in tab}
            return [view_rows[z.upper()] for z in self.ecuObjectList.get("zones", {})
                    if z.upper() in view_rows]
        rows = [list(row) for row in source]
        last_row = {row[0].upper(): i for i, row in enumerate(rows) if len(row) >= 2}
        for zone, index in last_row.items():
            if zone not in current or current[zone] == self._csvBaseline.get(zone):
                continue
            value = current[zone]
            if not value or value in ("None", "Disabled"):
                raise ValueError(f"Zone {zone}: invalid edited value; CSV was not saved")
            rows[index][1] = value
        return rows

    @Slot()
    def openCSVFile(self):
        path = os.path.join(os.path.dirname(__file__), "csv")
        fileName = QFileDialog.getOpenFileName(self, i18n().tr("Open CSV Zone File"), path, i18n().tr("CSV Files") + "(*.csv)")
        if fileName[0] == "":
            return

        self._resetCSVSnapshot()
        self._csvRows = []
        self.ui.treeView.clearZoneListValues()
        self.ui.setFilePathInWindowsTitle(fileName[0])
        self.fileLoaderThread.enable(fileName[0], 0)

    @Slot()
    def saveCSVFile(self):
        path = os.path.join(os.path.dirname(__file__), "csv")
        fileName = QFileDialog.getSaveFileName(self, i18n().tr("Save CSV Zone File"), path, i18n().tr("CSV Files") + "(*.csv)")
        if fileName[0] == "":
            return

        try:
            rows = self._rowsForCSVExport()
        except ValueError as exc:
            self.writeToOutputView(str(exc))
            return
        # A manual export must not replace the live read writer or stay open.
        with open(fileName[0], 'w', newline='', encoding='utf-8') as stream:
            csv.writer(stream).writerows(rows)
        self.ui.setFilePathInWindowsTitle(fileName[0])

    def __expandEnumRefs(self, ecuObjectList: dict):
        # Expand shared enum references: a field may use "params_ref": "<name>"
        # instead of an inline "params" list, and the list is defined once under
        # the top-level "enums" object. This keeps large repeated option lists
        # (e.g. FMUX source selectors) defined a single time. After expansion the
        # in-memory structure is identical to inline "params", so no other code
        # needs to know about references.
        enums = ecuObjectList.get("enums")
        if not isinstance(enums, dict):
            return
        def resolve(obj):
            if isinstance(obj, dict):
                ref = obj.get("params_ref")
                if ref is not None and "params" not in obj:
                    src = enums.get(ref)
                    if isinstance(src, list):
                        obj["params"] = [dict(entry) for entry in src]
                    else:
                        self.writeToOutputView(i18n().tr("Unknown enum reference: ") + str(ref))
                        obj["params"] = []
                for value in obj.values():
                    resolve(value)
            elif isinstance(obj, list):
                for value in obj:
                    resolve(value)
        resolve(ecuObjectList.get("zones", {}))

    @Slot()
    def openZoneFile(self):
        path = os.path.join(os.path.dirname(__file__), "json")
        fileName = QFileDialog.getOpenFileName(self, i18n().tr("Open JSON Zone File"), path, i18n().tr("JSON Files") + "(*.json)")
        if fileName[0] == "":
            return
        file = open(fileName[0], 'r', encoding='utf-8')
        jsonFile = file.read()
        self.ecuObjectList = json.loads(jsonFile.encode("utf-8"))
        # Do we need to include a JSON File and attach it to 'zones'
        if "include_zone_object" in self.ecuObjectList:
            includeZonePath = os.path.join(os.path.dirname(__file__), self.ecuObjectList["include_zone_object"])
            if os.path.exists(includeZonePath):
                includeZoneFile = open(includeZonePath, 'r', encoding='utf-8')
                includeJsonFile = includeZoneFile.read()
                includeObjectList = json.loads(includeJsonFile.encode("utf-8"))
                self.ecuObjectList["zones"].update(includeObjectList)
            else:
                self.writeToOutputView(i18n().tr("Include Zone file not found: ") + includeZonePath)

        # Expand any shared enum references (params_ref -> params) after the
        # optional include so referenced lists resolve for included zones too.
        self.__expandEnumRefs(self.ecuObjectList)

        self.updateEcuZonesAndKeys(self.ecuObjectList)
        self.ui.setFilePathInWindowsTitle("")

        success = self.configureCommunication()
        if success:
            self.ui.readZone.setEnabled(True)
            self.ui.writeZone.setEnabled(True)
            self.ui.flashEcu.setEnabled(False)
            self.ui.clearEcuFaults.setEnabled(True)
            self.ui.readEcuFaults.setEnabled(True)
            self.ui.rebootEcu.setEnabled(True)
            self.ui.commandsMenu.setEnabled(True)
            self.ui.disableEcoMode.setEnabled(True)
            self.ui.disableEcoModeAction.setEnabled(True)
            self.ui.visioparkCalibrationAction.setEnabled(True)
            self.ui.bruteforceKeyAction.setEnabled(True)
            self.ui.canFrameSnifferAction.setEnabled(True)
            self.updateEcuTxRxLabel()

    def _readZoneCsvSuggestion(self):
        label = self.ui.ecuComboBox.currentText().strip()
        if self.ui.ecuComboBox.currentIndex() > 0 and isinstance(getattr(self, "ecuObjectList", None), dict):
            zones = self.ecuObjectList.get("zones", self.ecuObjectList.get("ecu", {}))
            if isinstance(zones, dict):
                zoneObject = zones.get(self.ui.ecuComboBox.currentText())
                if isinstance(zoneObject, dict) and str(zoneObject.get("name", "")).strip():
                    label = str(zoneObject["name"]).strip()
        cleaned = "".join(ch if ch not in '<>:"/\\|?*' and ord(ch) >= 32 else " " for ch in label)
        cleaned = " ".join(cleaned.split()).strip(" .")
        if not cleaned:
            cleaned = "zone"
        stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        desktop = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DesktopLocation)
        if not desktop or not os.path.isdir(desktop):
            desktop = os.path.join(os.path.expanduser("~"), "Desktop")
            if not os.path.isdir(desktop):
                desktop = os.path.expanduser("~")
        return os.path.normpath(os.path.join(desktop, "%s_%s.csv" % (cleaned, stamp)))

    @Slot()
    def readZone(self):
        if self.serialController.isOpen():
            fileName = QFileDialog.getSaveFileName(self, i18n().tr("Save CSV Zone File"), self._readZoneCsvSuggestion(), i18n().tr("CSV Files") + "(*.csv)")
            if fileName[0] == "":
                return

            self._resetCSVSnapshot()
            self._csvRows = []
            self.ui.treeView.clearZoneListValues()

            # Open CSV for writing
            self.ui.setFilePathInWindowsTitle(fileName[0])
            self.stream = open(fileName[0], 'w', newline='', encoding='utf-8')
            self.csvWriter = csv.writer(self.stream)

            # Disable UI to prevent interruption
            self.setEnabled(False)

            # Setup CAN_EMIT_ID
            ecu = ">" + self.ecuObjectList["tx_id"] + ":" + self.ecuObjectList["rx_id"]

            # Setup LIN_ID if present
            lin = ""
            if "lin_id" in self.ecuObjectList:
                lin = "L" + self.ecuObjectList["lin_id"]

            if self.ecuObjectList["protocol"] == "uds":
                # Read Requested Zone or ALL Zones from ECU
                if self.ui.ecuComboBox.currentIndex() == 0:
                    self.udsCommunication.setZonesToRead(ecu, lin, self.ecuObjectList["zones"])
                else:
                    zone = {}
                    zone[self.ui.ecuComboBox.currentText()] = self.ecuObjectList["zones"][self.ui.ecuComboBox.currentText()];
                    self.udsCommunication.setZonesToRead(ecu, lin, zone)
            elif self.ecuObjectList["protocol"] == "kwp_is":
                # Read Requested Zone or ALL Zones from ECU
                if self.ui.ecuComboBox.currentIndex() == 0:
                    self.kwpisCommunication.setZonesToRead(ecu, lin, self.ecuObjectList["zones"])
                else:
                    zone = {}
                    zone[self.ui.ecuComboBox.currentText()] = self.ecuObjectList["zones"][self.ui.ecuComboBox.currentText()];
                    self.kwpisCommunication.setZonesToRead(ecu, lin, zone)
            elif self.ecuObjectList["protocol"] == "kwp_hab":
                # Read Requested Zone or ALL Zones from ECU
                if self.ui.ecuComboBox.currentIndex() == 0:
                    self.kwphabCommunication.setZonesToRead(ecu, lin, self.ecuObjectList["zones"])
                else:
                    zone = {}
                    zone[self.ui.ecuComboBox.currentText()] = self.ecuObjectList["zones"][self.ui.ecuComboBox.currentText()];
                    self.kwphabCommunication.setZonesToRead(ecu, lin, zone)
            else:
                self.writeToOutputView(i18n().tr("Protocol not supported yet!"))
        else:
            self.writeToOutputView(i18n().tr("Port not open!"))


    @Slot()
    def writeZone(self):
        if getattr(self, "_zoneWriteWorker", None) is not None:
            return
        if self.serialController.isOpen():
            # Setup text of changed zones and put it into MessageBox
            virginWrite = self.ui.virginWriteZone.isChecked()
            self.ui.virginWriteZone.setCheckState(Qt.Unchecked)
            text = ""
            changeCount = 0
            valueList = self.ui.treeView.getZoneListOfHexValue(virginWrite)
            for tabList in valueList:
                for zone in tabList:
                    text += str(zone) + "\r\n"
                    changeCount += 1
            if changeCount == 0:
                self.writeToOutputView(i18n().tr("Nothing changed"))
                return

            # Give some option to check values and to cancel the write
            changedialog = MessageDialog(self, i18n().tr("Write zone(s) to ECU"), i18n().tr("Write"), text)
            if MessageDialog.Rejected == changedialog.exec():
                return

            # Get the corresponding ECU Key from Combobox
            index = self.ui.ecuKeyComboBox.currentIndex()
            key = self.ui.ecuKeyComboBox.itemData(index)
            # Setup CAN_EMIT_ID
            ecu = ">" + self.ecuObjectList["tx_id"] + ":" + self.ecuObjectList["rx_id"]

            # Setup LIN_ID if present
            lin = ""
            if "lin_id" in self.ecuObjectList:
                lin = "L" + self.ecuObjectList["lin_id"]

            communication = {
                "uds": self.udsCommunication,
                "kwp_is": self.kwpisCommunication,
                "kwp_hab": self.kwphabCommunication,
            }.get(self.ecuObjectList["protocol"])
            if communication is None:
                self.writeToOutputView(i18n().tr("Protocol not supported yet!"))
                return
            arguments = (False, ecu, lin, key, valueList,
                         self.ui.writeSecureTraceability.isChecked())
            if self.diagtool_type.lower() == "bluetooth":
                self.startBluetoothZoneWrite(communication, arguments)
            else:
                communication.writeZoneList(*arguments)
        else:
            self.writeToOutputView(i18n().tr("Port not open!"))


    def startEngineRoutine(self, routine):
        if getattr(self, "_zoneWriteWorker", None) is not None:
            return
        if not self.serialController.isOpen():
            self.writeToOutputView("Port not open!")
            return
        title, rid, argument, description = ENGINE_ROUTINES[routine]
        target = dict(self.ecuObjectList or {})
        if not target.get('tx_id') or not target.get('rx_id'):
            self.writeToOutputView("Load an ECU JSON first so its address can be restored afterwards.")
            return
        target['bus'] = self.ui.canPinsComboBox.currentData() or 'DIAG'
        message = (description + "\n\nCompatibility is not checked automatically. "
                   "You are responsible for selecting the appropriate routine.\n"
                   "This runs the routine only: no automatic DTC clearing, voltage check, "
                   "ECU reset or ignition-cycle wizard.\n\n"
                   "Target: engine ECU 6A8/688 (regardless of the open JSON).\n"
                   "Start command: 3101" + rid + argument + "\nRun this routine?")
        if QMessageBox.question(self, title, message, QMessageBox.Yes | QMessageBox.No,
                                QMessageBox.No) != QMessageBox.Yes:
            return
        worker = EngineRoutineWorker(self.udsCommunication, routine, target,
                                     addressedBySelectLine(self.serialController), self)
        self._startDiagnosticWorker(worker, self.engineRoutineOutcome)

    @Slot(bool)
    def engineRoutineOutcome(self, ok):
        self.writeToOutputView("Engine routine completed; see result above" if ok else
                               "Engine routine incomplete - see log above")

    def startBluetoothZoneWrite(self, communication, arguments):
        self._startDiagnosticWorker(ZoneWriteWorker(communication, arguments, self), self.zoneWriteOutcome)

    def _startDiagnosticWorker(self, worker, outcome):
        self._zoneWriteWorker = worker
        # Disable inputs, not their parent containers: the main console
        # stays enabled for selection, scrolling and copying.
        names = ("command", "sendCommand", "openCSVFile", "saveCSVFile",
                 "openZoneFile", "syncZoneFiles", "diagtoolTypeComboBox",
                 "canPinsComboBox", "wsIpInput", "portNameComboBox",
                 "ConnectPort", "SearchConnectPort", "DisconnectPort",
                 "ecuComboBox", "ecuKeyComboBox", "readZone", "writeZone",
                 "flashEcu", "rebootEcu", "readEcuFaults", "clearEcuFaults",
                 "disableEcoMode", "writeSecureTraceability", "virginWriteZone",
                 "treeView", "mainMenu")
        self._zoneWriteControls = [(getattr(self.ui, name), getattr(self.ui, name).isEnabled())
                                   for name in names]
        for widget, enabled in self._zoneWriteControls:
            widget.setEnabled(False)
        self._zoneWriteWorker.log.connect(self.outputToTextEditCallback)
        self._zoneWriteWorker.outcome.connect(outcome)
        self._zoneWriteWorker.finished.connect(self.zoneWriteFinished)
        self._zoneWriteWorker.start()

    @Slot(bool)
    def zoneWriteOutcome(self, ok):
        self.writeToOutputView("Bluetooth write completed" if ok else
                               "Bluetooth write incomplete — see zone results above")

    @Slot()
    def zoneWriteFinished(self):
        for widget, enabled in self._zoneWriteControls:
            widget.setEnabled(enabled)
        pending = getattr(self, "_csvPendingBaseline", set())
        if pending:
            current = self._csvViewValues()
            for zone in pending:
                self._csvBaseline[zone] = current.get(zone)
            pending.clear()
        self._zoneWriteWorker.deleteLater()
        self._zoneWriteWorker = None

    def closeEvent(self, event):
        if getattr(self, "_zoneWriteWorker", None) is not None:
            self.writeToOutputView("Wait for the active diagnostic operation to finish before closing.")
            event.ignore()
        else:
            super().closeEvent(event)


    @Slot()
    def flashEcu(self):
        if self.serialController.isOpen():
            if self.ecuObjectList["protocol"] != "uds":
                self.writeToOutputView(i18n().tr("Protocol not supported yet!"))
                return

            # Check if we have the correct sketch version for Arduino. Only Vlud V1.9 sketch is supported.
            if self.diagtool_type.lower() == "serial":
                cmd = "V"
                self.writeToOutputView("> " + cmd)
                receiveData = self.serialController.sendReceive(cmd)
                self.writeToOutputView("< " + receiveData)
                if float(receiveData) > 1.9:
                    self.writeToOutputView(i18n().tr("Flashing only supported with sketch version V1.9"))
                    return

            path = os.path.join(os.path.dirname(__file__), "ulp")
            fileName = QFileDialog.getOpenFileName(self, i18n().tr("CAUTION... Flash CAL/ULP File"), path, i18n().tr("CAL Files") + "(*.cal)" + ";;" + i18n().tr("ULP Files") + "(*.ulp)")
            if fileName[0] == "":
                return

            # TODO: Make this more elegant
            # Give time to Close Dialog and Repaint
            QApplication.processEvents(QEventLoop.AllEvents, 1000)

            flashFile = DecodeCalUlpFile()
            fileOk = flashFile.decodeCalUlpFile(fileName[0], False)
            if fileOk == False:
                self.writeToOutputView(i18n().tr("File contains errors") + ": " + fileName[0])
                return

            # Give a warning and some option to cancel the Flash
            msg = QMessageBox()
            msg.setIcon(QMessageBox.Warning)
            msg.addButton(QMessageBox.Cancel)
            msg.addButton(QMessageBox.Ok)
            msg.setDefaultButton(QMessageBox.Cancel)
            msg.setWindowTitle(i18n().tr("CAUTION: Use at your own RISK!!!"))
            msg.setText(i18n().tr("Flashing ECU with:") + os.linesep + fileName[0] + os.linesep + os.linesep + i18n().tr("Do NOT Interrupt the flashing process!!!"))
            if QMessageBox.Cancel == msg.exec():
                return

            # Disable UI to prevent interruption
            self.setEnabled(False)

            self.writeToOutputView(i18n().tr("Fashing file") + ":" + fileName[0] )

            # Setup CAN_EMIT_ID
            ecu = ">" + self.ecuObjectList["tx_id"] + ":" + self.ecuObjectList["rx_id"]
            if self.ecuObjectList["protocol"] == "uds":
                self.udsCommunication.flashEcu(ecu, flashFile)
            else:
                self.writeToOutputView(i18n().tr("Protocol not supported yet!"))

            # Enable UI again
            self.setEnabled(True)
        else:
            self.writeToOutputView(i18n().tr("Port not open!"))


    @Slot()
    def rebootEcu(self):
        if self.serialController.isOpen():
            # Setup CAN_EMIT_ID
            ecu = ">" + self.ecuObjectList["tx_id"] + ":" + self.ecuObjectList["rx_id"]

            if self.ecuObjectList.get("name") in ("IVI", "BSRF", "RTBM"):
                # IVI/BSRF/RTBM require extended session and DTC read before reboot
                commands = [ecu, "1003", "190209", "1103"]
                for cmd in commands:
                    self.writeToOutputView("> " + cmd)
                    receiveData = self.serialController.sendReceive(cmd)
                    self.writeToOutputView("< " + receiveData)
                    if receiveData == "Timeout":
                        break
            elif self.ecuObjectList["protocol"] == "uds":
                self.udsCommunication.rebootEcu(ecu)
            elif self.ecuObjectList["protocol"] == "kwp_hab":
                self.kwphabCommunication.rebootEcu(ecu)
            else:
                self.writeToOutputView(i18n().tr("Protocol not supported yet!"))
        else:
            self.writeToOutputView(i18n().tr("Port not open!"))

    @Slot()
    def readEcuFaults(self):
        if self.serialController.isOpen():
            # Setup CAN_EMIT_ID
            ecu = ">" + self.ecuObjectList["tx_id"] + ":" + self.ecuObjectList["rx_id"]

            if self.ecuObjectList["protocol"] == "uds":
                dtc = self.udsCommunication.readEcuFaults(ecu)
                ParseDTC.parse(dtc, self.ecuObjectList.get("dtc_lookup", ""))
            else:
                self.writeToOutputView(i18n().tr("Protocol not supported yet!"))
        else:
            self.writeToOutputView(i18n().tr("Port not open!"))

    @Slot()
    def clearEcuFaults(self):
        if self.serialController.isOpen():
            # Setup CAN_EMIT_ID
            ecu = ">" + self.ecuObjectList["tx_id"] + ":" + self.ecuObjectList["rx_id"]

            # Give some option to cancel the Clear Fault Codes
            changedialog = MessageDialog(self, i18n().tr("Clearing Fault Codes of ECU:"), i18n().tr("Ok"), ecu)
            if MessageDialog.Rejected == changedialog.exec():
                return

            if self.ecuObjectList["protocol"] == "uds":
                self.udsCommunication.clearEcuFaults(ecu)
            else:
                self.writeToOutputView(i18n().tr("Protocol not supported yet!"))
        else:
            self.writeToOutputView(i18n().tr("Port not open!"))

    def selectEcuAddress(self, txId: str, rxId: str, protocol: str = "uds",
                         bus: str = "DIAG") -> bool:
        """Point the adapter at one fixed ECU on any transport. Both the
        ">tx:rx" line and configure() are issued; each transport uses one.
        Only the VCI reads `bus`; the ELM ignores it."""
        if not addressedBySelectLine(self.serialController):
            self.writeToOutputView("> configure tx=" + txId + " rx=" + rxId
                                   + " " + protocol + " " + bus)
            try:
                configured = self.serialController.configure(txId, rxId, protocol,
                                                             bus=bus)
            except Exception as error:                      # transport specific
                self.writeToOutputView("< " + str(error))
                return False
            self.writeToOutputView("< " + ("OK" if configured else "FAILED"))
            if configured is False:
                return False

        ecu = ">" + txId + ":" + rxId
        self.writeToOutputView("> " + ecu)
        receiveData = self.serialController.sendReceive(ecu)
        self.writeToOutputView("< " + str(receiveData))
        return bool(receiveData) and receiveData != "Timeout"

    def restoreEcuAddress(self):
        """Hand addressing back to the ECU selected in the main window."""
        if addressedBySelectLine(self.serialController):
            return
        if isinstance(self.ecuObjectList, dict) and self.ecuObjectList.get("tx_id"):
            self.configureCommunication()

    def sleepKeepingUiAlive(self, seconds: float):
        """time.sleep() that keeps the window repainting while it waits."""
        end = time.monotonic() + seconds
        while True:
            remaining = end - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(0.05, remaining))
            QApplication.processEvents(QEventLoop.AllEvents, 10)

    @Slot()
    def disableEcoMode(self):
        """Exit the energy saving mode as DiagBox does.

        Follows campaign/act/exiting_energy_saving_mode.s, branch BSI2010
        (BMF/BSI2010_EV, 752/652). No SecurityAccess: DiagBox uses none and the
        routine is not flagged secured in DSD.

        10 03 is required. The flowchart never asks for it - its OpenECU node
        does, out of sight - and the car answers 7F 31 22 without it."""
        if not self.serialController.isOpen():
            self.writeToOutputView(i18n().tr("Port not open!"))
            return

        txId, rxId = "752", "652"
        recoRequest, recoReply = "22F080", "62F080"        # ECUVE reco
        session, sessionReply = "1003", "5003"             # extended session
        closeSession = "1001"                              # ECUVE fini
        startRoutine, startReply = "3101DF0A3C", "7101DF0A"
        pollRoutine, pollReply = "3103DF0A", "7103DF0A"
        pollInterval, timeout, settle = 0.25, 10.0, 0.5    # Waitms, chrono, Waitms
        outcomes = {"02": "OK", "03": "NOK", "04": "STOP"}

        def classify(reply, expected):
            """(status, failure); status is frame byte 5."""
            if not reply or reply == "Timeout":
                return None, "ERROR"
            if reply[:2] == "7F":
                return None, "NACK"
            if not reply.startswith(expected) or len(reply) < len(expected) + 2:
                return None, "ERROR"
            return reply[len(expected):len(expected) + 2], None

        # OpenECU BMF/BSI2010_EV
        if not self.selectEcuAddress(txId, rxId):
            self.writeToOutputView("Eco mode: could not address the BSI on "
                                   + txId + "/" + rxId + ".")
            self.restoreEcuAddress()
            return

        opened = False
        try:
            if not self.udsCommunication.writeECUCommand(recoRequest).startswith(recoReply):
                self.writeToOutputView("Eco mode: no " + recoReply + " answer to the "
                                       "identification read, is this a BSI2010?")
                return
            if not self.udsCommunication.writeECUCommand(session).startswith(sessionReply):
                self.writeToOutputView("Eco mode: the ECU refused session " + session + ".")
                return
            opened = True
            self.writeToOutputView("Eco mode: extended session " + session + " open.")

            self.writeToOutputView("Eco mode: exit from energy economy mode in progress...")
            started = time.monotonic()
            reply = self.udsCommunication.writeECUCommand(startRoutine)
            status, failure = classify(reply, startReply)

            # DiagBox order: wait, poll, stopwatch, frame, status - so a late
            # answer still counts as late.
            while failure is None and status == "01":
                self.sleepKeepingUiAlive(pollInterval)
                reply = self.udsCommunication.writeECUCommand(pollRoutine)
                if time.monotonic() - started >= timeout:
                    failure = "TIMEOUT"
                    break
                status, failure = classify(reply, pollReply)

            outcome = failure if failure else outcomes.get(status, "ERROR")

            if outcome == "OK":
                message = "energy economy mode exited"
            elif outcome == "NOK":
                detail = reply[10:12] if len(reply) >= 12 else ""   # byte 6
                message = ("not performed, telecoding error" if detail == "07"
                           else "not performed")
            elif outcome == "TIMEOUT":
                message = "took too long"
            elif outcome == "NACK":
                nrc = reply[4:6] if len(reply) >= 6 else "?"
                message = "refused by the ECU, NRC " + nrc
                if nrc == "22":
                    message += " (conditions not correct; the extended session is "
                    message += "already open, so that is not the cause)"
            else:
                message = "routine communication error"

            self.writeToOutputView("Eco mode: status " + str(status) + " -> " + outcome
                                   + " (" + message + "), "
                                   + ("%.1f" % (time.monotonic() - started)) + " s")
            self.sleepKeepingUiAlive(settle)
        finally:
            if opened:
                self.udsCommunication.writeECUCommand(closeSession)   # fini
            self.restoreEcuAddress()

    @Slot()
    def visioparkCalibration(self):
        if not self.serialController.isOpen():
            self.writeToOutputView(i18n().tr("Port not open!"))
            return

        # Get key from currently loaded JSON
        index = self.ui.ecuKeyComboBox.currentIndex()
        if index < 0:
            self.writeToOutputView("No ECU key selected. Load NAC or RCC zone file first.")
            return
        key = self.ui.ecuKeyComboBox.itemData(index)

        ecu = ">764:664"

        # Select NAC/RCC ECU
        self.writeToOutputView("> " + ecu)
        receiveData = self.serialController.sendReceive(ecu)
        self.writeToOutputView("< " + receiveData)
        if receiveData == "Timeout":
            return

        # Start diagnostic session (1003)
        if not self.udsCommunication.startDiagnosticMode():
            return

        # Unlock ECU with key from JSON (2703 -> compute seed -> 2704)
        seed = self.udsCommunication.unlockingServiceForConfiguration(key)
        if len(seed) == 0:
            self.udsCommunication.stopDiagnosticMode()
            return

        time.sleep(2)

        if not self.udsCommunication.sendUnlockingResponseForConfiguration(seed):
            self.udsCommunication.stopDiagnosticMode()
            return

        # Start dynamic Visiopark calibration routine
        self.writeToOutputView("Starting Visiopark dynamic calibration...")
        receiveData = self.udsCommunication.writeECUCommand("3101DF0C")
        if len(receiveData) < 4 or receiveData[:4] != "7101":
            self.writeToOutputView("Failed to start calibration: " + receiveData)
            self.udsCommunication.stopDiagnosticMode()
            return

        # Open polling dialog
        dialog = VisioparkCalibrationDialog(self.udsCommunication, self.writeToOutputView, self)
        dialog.exec()

        # Stop diagnostic session (1001)
        self.udsCommunication.stopDiagnosticMode()

    @Slot()
    def bruteforceKey(self):
        if not self.serialController.isOpen():
            self.writeToOutputView(i18n().tr("Port not open!"))
            return
        if not isinstance(self.ecuObjectList, dict) or not self.ecuObjectList.get("tx_id"):
            self.writeToOutputView("No ECU loaded. Load an ECU zone file first.")
            return
        tx = self.ecuObjectList.get("tx_id", "")
        rx = self.ecuObjectList.get("rx_id", "")
        proto = self.ecuObjectList.get("protocol", "uds")
        dialog = EcuKeyBruteforceDialog(
            self.serialController, tx, rx, proto, self.writeToOutputView, self
        )
        dialog.exec()

    @Slot()
    def openCanFrameSniffer(self):
        """Open the CAN-frame sniffer + PIN extractor dialog.

        Uses the existing PyPSADiag serial connection (must be connected
        via the main "Connect" button first).  The dialog drives the
        adapter into ATMA (Monitor All) mode on the 500 kbps HS-CAN-DIAG
        bus (OBD pins 6/14), aggregates frames with IDs 0x072 (challenge,
        ECM) and 0x0A8 (response, BSI), and feeds captured pairs to the
        PIN extractor to recover the 4-char ASCII PIN.

        All status / error / debug output goes to PyPSADiag's main console.
        Non-modal — user can keep working in the main window while sniff
        is running.
        """
        if not self.serialController.isOpen():
            self.writeToOutputView(
                "[PinExtractor] Connect to OBD via PyPSADiag main window first "
                "(serial mode, ELM327 adapter on COM port).")
            return

        # The dialog borrows the raw pyserial.Serial held by the SerialPort
        # transport.  VCI / Bluetooth / WebSocket modes don't expose a raw
        # serial object, so we bail out cleanly if that's the case.
        transport = getattr(self.serialController, 'transport', None)
        raw_serial = getattr(transport, 'serialPort', None)
        if raw_serial is None or not hasattr(raw_serial, 'is_open'):
            self.writeToOutputView(
                "[PinExtractor] Requires a serial-port connection (Arduino "
                "or raw ELM327 adapter on COM port).  Current transport "
                "does not expose a raw serial object.")
            return

        # The sniffer drives raw_serial directly (ATMA monitor mode) and does
        # NOT take the adapter's I/O lock. Suspend the BluetoothAdapter
        # keep-alive for the dialog's lifetime — otherwise its periodic
        # ATI/3E80 writes abort ATMA every 2 s and the sniffer captures
        # nothing. getattr() keeps this a no-op for serial/VCI transports.
        pause = getattr(transport, 'pause_keep_alive', None)
        resume = getattr(transport, 'resume_keep_alive', None)
        if callable(pause):
            pause()

        # Lazy import so sniffer deps don't slow main startup
        from CanFrameSniffDialog import CanFrameSniffDialog
        # Keep a reference so the dialog isn't GC'd when this slot returns
        self._canFrameSnifferDialog = CanFrameSniffDialog(
            serial_port=raw_serial,
            log_callback=self.writeToOutputView,
            parent=self)
        if callable(resume):
            self._canFrameSnifferDialog.finished.connect(lambda *_: resume())
        self._canFrameSnifferDialog.show()

    @Slot()
    def csvReadCallback(self, value: list):
        # Did we had an empty line in CSV? Then skip it.
        if len(value) >= 2:
            self.ui.treeView.changeZoneOption(value[0], value[1])
        self._rememberCSVRow(value)

    @Slot()
    def readZoneListDoneCallback(self):
        self._closeReadCSV()
        self.ui.flashEcu.setEnabled(True)

        # Enable UI again
        self.setEnabled(True)
        if getattr(self, "_csvRows", None) is not None:
            self._csvBaseline = self._csvViewValues()
            self._csvPendingBaseline = set()

    @Slot()
    def updateZoneDataback(self, zoneData: str, value: str):
        self.ui.treeView.changeZoneOption(zoneData, value)
        if getattr(self, "_csvRows", None) is not None:
            zone = zoneData.upper()
            for row in reversed(self._csvRows):
                if len(row) >= 2 and row[0].upper() == zone:
                    row[1] = value
                    if self.ui.treeView.isEnabled():
                        self._csvBaseline[zone] = self._csvViewValues().get(zone)
                    else:
                        if not hasattr(self, "_csvPendingBaseline"):
                            self._csvPendingBaseline = set()
                        self._csvPendingBaseline.add(zone)
                    break

    @Slot()
    def outputToTextEditCallback(self, text: str):
        self.writeToOutputView(text)

    @Slot()
    def serialPacketReceiverCallback(self, packet: list, time: float):
        self.writeToOutputView(str(packet))
        if self.stream != None:
            self._rememberCSVRow(packet)
            self.csvWriter.writerow(packet)
            self.stream.flush()


if __name__ == "__main__":
  app = QApplication(sys.argv)

  window = MainWindow(app)
  window.show()

  sys.exit(app.exec())
