<html>
<head>
<title>
<?php
$DUP=FALSE;
if ($_REQUEST["GNSS_ID"]) {
   if ($_REQUEST["DUP"]) {
      echo "Add GNSS Receiver based on an existing receiver";
      $Editing=TRUE;
      $DUP=TRUE;
      }
   else {
      echo "Edit GNSS Receiver";
      $Editing=TRUE;
      }
   }
else {
   echo "Add GNSS Receiver";
   $Editing=FALSE;
   }

?>
</title>

<link rel="stylesheet" type="text/css" href="/Dashboard/style.css"></link>
<link rel="stylesheet" type="text/css" href="/Dashboard/tcui-styles.css">
<script src="//ajax.googleapis.com/ajax/libs/jquery/1.9.1/jquery.min.js"></script>
<script src="/Dashboard/jquery.tablesorter.min.js"></script>
<body class="page">
<div class="container clearfix">
  <div style="padding: 10px 10px 10px 0 ;"> <a href="http://construction.trimble.com/">
        <img src="/Dashboard/trimble-logo.png" alt="Trimble Logo" id="logo"> </a>
      </div>
  <!-- end #logo-area -->
</div>
<div id="content-area">
<div id="content">
<div id="main-content" class="clearfix">

<?php
#   error_reporting(E_ALL);
#   include 'error.php.inc';
   include 'db.inc.php';
   include 'security.inc.php';

   function gnss_ensure_radio_columns($db) {
      $existing = array();
      $pragma = $db->query('PRAGMA table_info(GNSS)');
      if ($pragma) {
         while ($col = $pragma->fetchArray(SQLITE3_ASSOC)) {
            $existing[$col['name']] = true;
         }
      }
      $columns = array(
         'RadioBand' => 'TEXT',
         'RadioNetworkNumber' => 'INTEGER',
         'RadioFrequency' => 'NUMERIC',
         'RadioWirelessMode' => 'INTEGER',
         'RadioActiveChanSpacing' => 'NUMERIC',
         'UseHTTPS' => 'BOOLEAN',
         'VerifyTLS' => 'BOOLEAN',
         'VerboseStatus' => 'BOOLEAN',
         'Serial_Number' => 'TEXT',
         'RefStationName' => 'TEXT'
      );
      foreach ($columns as $name => $type) {
         if (!isset($existing[$name])) {
            $db->exec('ALTER TABLE GNSS ADD COLUMN ' . $name . ' ' . $type);
         }
      }
   }

   function gnss_wireless_modes_sorted($modes) {
      uasort($modes, function($a, $b) {
         return strcasecmp($a, $b);
      });
      return $modes;
   }

   function gnss_radio_wireless_modes() {
      $paths = array(
         '/usr/lib/cgi-bin/Dashboard/radio_wireless_modes.json',
         dirname(__DIR__) . '/cgi/radio_wireless_modes.json',
      );
      foreach ($paths as $path) {
         if (is_readable($path)) {
            $raw = json_decode(file_get_contents($path), true);
            if (is_array($raw)) {
               return gnss_wireless_modes_sorted($raw);
            }
         }
      }
      return array();
   }

   function gnss_radio_wireless_mode_xml_names() {
      $paths = array(
         '/usr/lib/cgi-bin/Dashboard/radio_wireless_mode_xml_names.json',
         dirname(__DIR__) . '/cgi/radio_wireless_mode_xml_names.json',
      );
      foreach ($paths as $path) {
         if (is_readable($path)) {
            $raw = json_decode(file_get_contents($path), true);
            if (is_array($raw)) {
               return $raw;
            }
         }
      }
      return array();
   }

   function gnss_radio_wireless_mode_display_name($mode_id, $modes, $xml_names) {
      $key = (string)(int)$mode_id;
      if (isset($xml_names[$key])) {
         return $xml_names[$key];
      }
      if (isset($modes[$key])) {
         return $modes[$key];
      }
      return (string)$mode_id;
   }

   $user_id = gnss_require_user_id(gnss_open_db());

   if ($_REQUEST["GNSS_ID"]) {
      if ($DUP) {
         echo "Add GNSS Receiver based on existing";
         }
      else {
         echo "Edit GNSS Receiver";
         }
      $db = gnss_open_db();
      gnss_ensure_radio_columns($db);
      gnss_ensure_https_column($db);
      $gnss_id = gnss_verify_gnss_owner($db, $_REQUEST["GNSS_ID"], $user_id);
      $stmt = $db->prepare('SELECT * FROM GNSS WHERE id=?');
      $stmt->bindValue(1, $gnss_id, SQLITE3_INTEGER);
      $result = $stmt->execute();

      if (!($result))
        {
        showerror();
        }
      $row = $result->fetchArray(SQLITE3_ASSOC);
      if ($DUP) {
         $row["Address"]="";
         }
   //   echo $result->numColumns();
      // Display the results
      }
   else {
      echo "Add GNSS Receiver";
      $Editing=FALSE;
      }

   // Live STATUS values for "Use Current" on auto-seeded fields.
   $status_current = array(
      "Serial_Number" => "",
      "Ref_Name" => "",
      "RefStationName" => "",
   );
   if (!empty($Editing) && empty($DUP) && !empty($gnss_id) && !empty($db)) {
      $status_stmt = $db->prepare('SELECT Serial_Number, Ref_Name, RefStationName FROM STATUS WHERE id=?');
      if ($status_stmt) {
         $status_stmt->bindValue(1, $gnss_id, SQLITE3_INTEGER);
         $status_result = $status_stmt->execute();
         if ($status_result) {
            $status_row = $status_result->fetchArray(SQLITE3_ASSOC);
            if ($status_row) {
               foreach ($status_current as $key => $unused) {
                  if (isset($status_row[$key]) && $status_row[$key] !== null && strval($status_row[$key]) !== "") {
                     $status_current[$key] = strval($status_row[$key]);
                  }
               }
            }
         }
      }
   }

   $radio_wireless_modes = gnss_radio_wireless_modes();
   $radio_wireless_xml_names = gnss_radio_wireless_mode_xml_names();
   $combo_receiver_types = array("191", "193", "329"); // R750-2, MPS566-2, R780-2
   $receiver_type_value = (!empty($row) && !empty($row["Reciever_Type"])) ? (string)$row["Reciever_Type"] : "";
   $radio_band = (!empty($row) && !empty($row["RadioBand"])) ? $row["RadioBand"] : "900";
   if (in_array($receiver_type_value, $combo_receiver_types, true)) {
      $radio_band = "combo";
   }
   $radio_network_number = (!empty($row) && $row["RadioNetworkNumber"] !== null && $row["RadioNetworkNumber"] !== "") ? $row["RadioNetworkNumber"] : "1";
   $radio_frequency = (!empty($row) && $row["RadioFrequency"] !== null && $row["RadioFrequency"] !== "") ? $row["RadioFrequency"] : "450.000";
   $radio_wireless_mode = (!empty($row) && $row["RadioWirelessMode"] !== null && $row["RadioWirelessMode"] !== "") ? $row["RadioWirelessMode"] : "0";
   $radio_active_chan_spacing = (!empty($row) && $row["RadioActiveChanSpacing"] !== null && $row["RadioActiveChanSpacing"] !== "") ? $row["RadioActiveChanSpacing"] : "12.5";
   $use_https = (!empty($row) && gnss_use_https_enabled($row["UseHTTPS"]));
   $verify_tls = (!empty($row) && gnss_verify_tls_enabled(isset($row["VerifyTLS"]) ? $row["VerifyTLS"] : false));
   $verbose_status = (!empty($row) && !empty($row["VerboseStatus"]) && (string)$row["VerboseStatus"] !== "0");
   $receiver_port = (!empty($row) && $row["Port"] !== null && $row["Port"] !== "") ? $row["Port"] : "80";
   $receiver_address = (!empty($row) && !empty($row["Address"])) ? $row["Address"] : "";
   $receiver_url = gnss_receiver_url($receiver_address, $receiver_port, $use_https);

?>

</H1>

<form name="input" action="/cgi-bin/Dashboard/Do_Edit_GNSS.py" method="post">

<?php
//var_dump($row);

echo '<input name="User_ID" type="hidden" value="'.h($user_id).'">';
echo gnss_csrf_field((string)$user_id);

$User_ID=$user_id;
if ($User_ID=="") {
    exit ("Internal Error: No User ID");
    }

if ($Editing && !$DUP) {
   echo '<input name="GNSS_ID" type="hidden" value="'.h($gnss_id).'">';
   }

?>

<p/>
<table border="0">
<tr><td>
Name:
</td><td>
<input name="Name" type="text" value="<?php echo $row["name"] ?>"/>
</td></tr>

<tr><td>
Enabled:
</td><td>
<input name="Enabled" type="checkbox" <?php echo ($row["Enabled"]==1)?"checked":""; echo ($Editing?"":"checked") ?>/>
</td></tr>

<tr><td>
Receiver Group:
</td><td>
<input name="Loc_Group" type="text" value="<?php echo $row["Loc_Group"] ?>"/>
</td></tr>



<tr><td>
Address:
</td><td>
<input name="Address" id="Address" type="text" value="<?php echo h($receiver_address); ?>">
</td></tr>

<tr><td>
Port:
</td><td>
<input name="Port" id="Port" type="number" min="1" max="65535" step="1" value="<?php echo h($receiver_port); ?>" />
<?php if ($receiver_url !== "") { ?>
  <a id="receiver-link" target="_blank" href="<?php echo h($receiver_url); ?>" tabindex="-1"><?php echo h($receiver_url); ?></a>
<?php } else { ?>
  <a id="receiver-link" target="_blank" href="#" style="display:none;" tabindex="-1"></a>
<?php } ?>
</td></tr>

<tr><td>
HTTPS:
</td><td>
<input name="UseHTTPS" id="UseHTTPS" type="checkbox" <?php echo ($use_https?"checked":""); ?>/>
</td></tr>

<tr class="verify-tls-field"><td>
Verify TLS:
</td><td>
<input name="VerifyTLS" id="VerifyTLS" type="checkbox" <?php echo ($verify_tls?"checked":""); ?>/>
<span style="margin-left:0.5em;color:#666;">Validate the receiver certificate (leave unchecked for self-signed)</span>
</td></tr>

<tr><td>
Firmware to install:
</td><td>
<select required name="Firmware">
  <option value="Released" <?php echo ($row["Firmware"]=="Released")?"selected":"" ?>>Released</option>
  <option value="Beta" <?php echo ($row["Firmware"]=="Beta")?"selected":"" ?>>Beta</option>
  <option value="Branch" <?php echo ($row["Firmware"]=="Branch")?"selected":"" ?> <?php echo ($Editing?"":"selected") ?> >Branch</option>
  <option value="Trunk" <?php echo ($row["Firmware"]=="Trunk")?"selected":"" ?>>Trunk</option>
  <option value="Unmanaged" <?php echo ($row["Firmware"]=="Unmanaged")?"selected":"" ?>>Unmanaged</option>
  <option value="EOL" <?php echo ($row["Firmware"]=="EOL")?"selected":"" ?>>EOL</option>
</select>
</td></tr>


<tr><td>
Receiver:
</td><td>
<select required name=Receiver_Type>
  <option value="162" <?php echo ($row["Reciever_Type"]=="138")?"selected":"" ?>>Alloy</option>
  <option value="112" <?php echo ($row["Reciever_Type"]=="112")?"selected":"" ?>>Ag542</option>
  <option value="240" <?php echo ($row["Reciever_Type"]=="240")?"selected":"" ?>>BD935</option>
  <option value="164" <?php echo ($row["Reciever_Type"]=="164")?"selected":"" ?>>BX992-INS</option>
  <option value="508" <?php echo ($row["Reciever_Type"]=="508")?"selected":"" ?>>BX992-MS</option>
  <option value="509" <?php echo ($row["Reciever_Type"]=="509")?"selected":"" ?>>BX992-SPS</option>
  <option value="193" <?php echo ($row["Reciever_Type"]=="193")?"selected":"" ?>>MPS566-2</option>
  <option value="330" <?php echo ($row["Reciever_Type"]=="330")?"selected":"" ?>>MP86</option>
  <option value="331" <?php echo ($row["Reciever_Type"]=="331")?"selected":"" ?>>MS86</option>
  <option value="138" <?php echo ($row["Reciever_Type"]=="138")?"selected":"" ?>>SPS356</option>
  <option value="250" <?php echo ($row["Reciever_Type"]=="250")?"selected":"" ?>>SPS585</option>
  <option value="38"  <?php echo  ($row["Reciever_Type"]=="38")?"selected":"" ?>>SPS850</option>
  <option value="59"  <?php echo  ($row["Reciever_Type"]=="59")?"selected":"" ?>>SPS851</option>
  <option value="107" <?php echo ($row["Reciever_Type"]=="107")?"selected":"" ?>>SPS852</option>
  <option value="118" <?php echo ($row["Reciever_Type"]=="118")?"selected":"" ?> <?php echo ($Editing?"":"selected") ?>>SPS855</option>
  <option value="101" <?php echo ($row["Reciever_Type"]=="101")?"selected":"" ?>>SPS985</option>
  <option value="169" <?php echo ($row["Reciever_Type"]=="169")?"selected":"" ?>>SPS986</option>
  <option value="100" <?php echo ($row["Reciever_Type"]=="100")?"selected":"" ?>>R10</option>
  <option value="188" <?php echo ($row["Reciever_Type"]=="188")?"selected":"" ?>>R750</option>
  <option value="191" <?php echo ($row["Reciever_Type"]=="191")?"selected":"" ?>>R750-2</option>
  <option value="327" <?php echo ($row["Reciever_Type"]=="327")?"selected":"" ?>>R780</option>
  <option value="329" <?php echo ($row["Reciever_Type"]=="329")?"selected":"" ?>>R780-2</option>
  <option value="76"  <?php echo  ($row["Reciever_Type"]=="76")?"selected":"" ?>>NetR9</option>
</select>
</td></tr>

<tr><td>
Admin password:
</td><td>
<input name="Password" type="text" value="<?php echo ($Editing && !empty($row["Password"])) ? h(gnss_display_receiver_password($row["Password"])) : ''; ?>" autocomplete="off" placeholder="Receiver admin password"/>
</td></tr>

<tr><td>
Serial Number:
</td><td>
<input name="Serial_Number" id="Serial_Number" type="text" value="<?php echo ($Editing && isset($row["Serial_Number"])) ? h($row["Serial_Number"]) : ''; ?>" placeholder="Blank = set on first successful check"/>
<?php if ($status_current["Serial_Number"] !== "") { ?>
<button type="button" onclick="document.getElementById('Serial_Number').value=<?php echo htmlspecialchars(json_encode($status_current['Serial_Number']), ENT_QUOTES, 'UTF-8'); ?>">Use Current</button>
<span><?php echo h($status_current["Serial_Number"]); ?></span>
<?php } ?>
</td></tr>

<tr><td>
Position Type:
</td><td>
<input name="Pos_Type" type="text" value="<?php echo $row["Pos_Type"]?$row["Pos_Type"]:"RTK" ?>"/>
</td></tr>

<tr><td>
RTK Ref:
</td><td>
<input name="RefStationName" id="RefStationName" type="text" size="20" maxlength="16" value="<?php echo ($Editing && isset($row["RefStationName"])) ? h($row["RefStationName"]) : ""; ?>" placeholder="Blank = set on first successful RTK check"/>
<?php if ($status_current["RefStationName"] !== "") { ?>
<button type="button" onclick="document.getElementById('RefStationName').value=<?php echo htmlspecialchars(json_encode($status_current['RefStationName']), ENT_QUOTES, 'UTF-8'); ?>">Use Current</button>
<span><?php echo h($status_current["RefStationName"]); ?></span>
<?php } ?>
</td></tr>

<tr><td>
Static:
</td><td>
<input name="Static" type="checkbox" <?php echo ($row["Static"]==1?"checked":""); ?>/>
</td></tr>

<tr><td>
Low Latency:
</td><td>
<input name="LowLatency" type="checkbox" <?php echo ($row["LowLatency"]==1?"checked":""); ?>/>
</td></tr>

<tr><td>
Elevation Mask:
</td><td>
<input name="Elev_Mask" type="text" value="<?php echo $row["Elev_Mask"]?$row["Elev_Mask"]:"10" ?>"/>
</td></tr>

<tr><td>
PDOP:
</td><td>
<input name="PDOP" type="text" value="<?php echo $row["PDOP"]?$row["PDOP"]:"99" ?>"/>
</td></tr>

<tr><td>
Frequencies:
</td><td>
<select required name="Frequencies">
  <option value="1" <?php echo ($row["Frequencies"]=="1")?"selected":"" ?>> Single </option>
  <option value="2" <?php echo ($row["Frequencies"]=="2")?"selected":"" ?>> Dual </option>
  <option value="3" <?php echo ($row["Frequencies"]=="3")?"selected":"" ?> <?php echo ($Editing?"":"selected") ?>>Triple</option>
</select>
</td></tr>


<tr><td>
GPS Enabled:
</td><td>
<input name="GPS" type="checkbox" <?php echo ($row["GPS"]==1?"checked":""); echo ($Editing?"":"checked") ?>/>
</td></tr>

<tr><td>
GLONASS Enabled:
</td><td>
<input name="GLN" type="checkbox" <?php echo ($row["GLN"]==1?"checked":""); echo ($Editing?"":"checked") ?>/>
</td></tr>

<tr><td>
Galileo Enabled:
</td><td>
<input name="GAL" type="checkbox" <?php echo ($row["GAL"]==1?"checked":""); echo ($Editing?"":"checked") ?>/>
</td></tr>

<tr><td>
BDS Enabled:
</td><td>
<input name="BDS" type="checkbox" <?php echo ($row["BDS"]==1?"checked":""); echo ($Editing?"":"checked") ?>/>
</td></tr>

<tr><td>
QZSS Enabled:
</td><td>
<input name="QZSS" type="checkbox" <?php echo ($row["QZSS"]==1?"checked":""); echo ($Editing?"":"checked") ?>/>
</td></tr>

<tr><td>
SBAS Enabled:
</td><td>
<input name="SBAS" type="checkbox" <?php echo ($row["SBAS"]==1?"checked":""); echo ($Editing?"":"checked") ?>/>
</td></tr>

<tr><td>
Authentication:
</td><td>
<select required name="Auth">
  <option value="no" <?php echo ($row["Auth"]=="no"?"selected":""); echo ($Editing?"checked":"") ?>>None</option>
  <option value="anonymous" <?php echo ($row["Auth"]=="anonymous"?"selected":""); echo ($Editing?"":"selected") ?>>Enabled with Anonymous Access</option>
  <option value="yes" <?php echo ($row["Auth"]=="yes"?"selected":""); ?>>Enabled</option>
</select>
</td></tr>

<tr><td>
Nagios Monitor:
</td><td>
<input name="NAGIOS" type="checkbox" <?php echo ($row["NAGIOS"]==1?"checked":""); echo ($Editing?"":"checked") ?>/>
</td></tr>

<tr><td>
Verbose Status:
</td><td>
<input name="VerboseStatus" id="VerboseStatus" type="checkbox" <?php echo ($verbose_status?"checked":""); ?>/>
<span style="margin-left:0.5em;color:#666;">Log Status_Update timings to SysLog/Status_Update_&lt;id&gt;.log (this receiver only)</span>
</td></tr>
</table>
<p/>

<table>
<caption>Reference Point & Antenna</caption>
<tr><td>
Type:
</td><td>
<select required name="Antenna">
  <option value="209" <?php echo ($row["Antenna"]=="209"?"selected":""); ?>>GNSS Choke Ring</option>
  <option value="85" <?php echo ($row["Antenna"]=="85"?"selected":""); ?>>Zephyr</option>
  <option value="86" <?php echo ($row["Antenna"]=="86"?"selected":""); ?>>Zephyr Geodetic</option>
  <option value="194" <?php echo ($row["Antenna"]=="194"?"selected":""); ?>>GA510</option>
  <option value="250" <?php echo ($row["Antenna"]=="250"?"selected":""); ?>>GA530</option>
  <option value="470" <?php echo ($row["Antenna"]=="470"?"selected":""); ?>>GA830</option>
  <option value="784" <?php echo ($row["Antenna"]=="784"?"selected":""); ?>>MP86</option>
  <option value="379" <?php echo ($row["Antenna"]=="379"?"selected":""); ?>>SPS585</option>
  <option value="147" <?php echo ($row["Antenna"]=="147"?"selected":""); ?>>SPS985</option>
  <option value="569" <?php echo ($row["Antenna"]=="569"?"selected":""); ?>>SPS986</option>
  <option value="569" <?php echo ($row["Antenna"]=="146"?"selected":""); ?>>R10</option>
  <option value="721" <?php echo ($row["Antenna"]=="721"?"selected":""); ?>>R780</option>
  <option value="758" <?php echo ($row["Antenna"]=="758"?"selected":""); ?>>R780-2</option>
  <option value="184" <?php echo ($row["Antenna"]=="184"?"selected":""); ?>>Zephyr 2</option>
  <option value="185" <?php echo ($row["Antenna"]=="185"?"selected":""); ?>>Zephyr Geodetic 2</option>
  <option value="265" <?php echo ($row["Antenna"]=="265"?"selected":""); ?>>Zephyr Geodetic 2 ROHS</option>
  <option value="570" <?php echo ($row["Antenna"]=="570"?"selected":""); echo ($Editing?"":"selected") ?>>Zephyr 3 Base</option>
  <option value="513" <?php echo ($row["Antenna"]=="513"?"selected":""); ?>>Zephyr 3 Geodetic</option>
  <option value="512" <?php echo ($row["Antenna"]=="512"?"selected":""); ?>>Zephyr 3 Rover</option>
  <option value="146" <?php echo ($row["Antenna"]=="146"?"selected":""); ?>>R10</option>
</select>
</td></tr>

<tr><td>
Antenna Height:
</td><td>
<input name="Ant_Height" type="number" min="-.1" max="4" step="0.0001" value="<?php echo ($row["Ant_Height"])?$row["Ant_Height"]:"0"; echo ($Editing)?"":"0"?>">
</td></tr>

<tr><td>
Measurement Method:
</td><td>
<select required name="Measurement_Method">
  <option value="APC" <?php echo ($row["Measurement_Method"]=="APC"?"selected":""); ?>>APC</option>
  <option value="ARP" <?php echo ($row["Measurement_Method"]=="ARP"?"selected":""); echo ($Editing?"":"selected") ?>>ARP</option>
  <option value="BottomOfReceiverWnoAntennas" <?php echo ($row["Measurement_Method"]=="BottomOfReceiverWnoAntennas"?"selected":""); echo ($Editing?"":"selected") ?>>BottomOfReceiverWnoAntennas</option>

BottomOfReceiverWnoAntennas
</select>
</td></tr>

<tr><td>
Point Name:
</td><td>
<input name="Ref_Name" id="Ref_Name" type="text" size="20" maxlength="16" value="<?php echo ($Editing && isset($row["Ref_Name"])) ? h($row["Ref_Name"]) : ""; ?>" placeholder="Blank = set on first successful check"/>
<?php if ($status_current["Ref_Name"] !== "") { ?>
<button type="button" onclick="document.getElementById('Ref_Name').value=<?php echo htmlspecialchars(json_encode($status_current['Ref_Name']), ENT_QUOTES, 'UTF-8'); ?>">Use Current</button>
<span><?php echo h($status_current["Ref_Name"]); ?></span>
<?php } ?>
</td></tr>

<tr><td>
Point Code:
</td><td>
<input name="Ref_Code" type="text" size="40" maxlength="40" value="<?php echo $row["Ref_Code"]?$row["Ref_Code"]:"" ?>"/>
</td></tr>


<tr><td>
Latitude:
</td><td>
<input name="Ref_Lat" type="text" value="<?php echo $row["Ref_Lat"]?$row["Ref_Lat"]:"40.295269094" ?>"/>
</td></tr>

<tr><td>
Latitude:
</td><td>
<input name="Ref_Long" type="text" value="<?php echo $row["Ref_Lat"]?$row["Ref_Long"]:"-104.997829081" ?>"/>
</td></tr>

<tr><td>
Mark Height:
</td><td>
<input name="Ref_Height" type="text" value="<?php echo $row["Ref_Height"]?$row["Ref_Height"]:"1486.972" ?>"/>
</td></tr>
</table>


<p/>

<table>
<tr><caption>Logging</caption>
<tr><td>
Enabled:
</td><td>
<input name="Logging_Enabled" type="checkbox" <?php echo ($row["Logging_Enabled"]==1?"checked":""); echo ($Editing?"":"checked")?>/>
</td></tr>

<tr><td>
Duration:
</td><td>
<input name="Logging_Duration" type="number" min="1" max="1440" step="1" value="<?php echo ($row["Logging_Duration"])?$row["Logging_Duration"]:60 ?>" />
</td></tr>

<tr><td>
Measurement Rate:
</td><td>
<input name="Logging_Measurement_Interval" type="text" value="<?php echo $row["Logging_Measurement_Interval"]?$row["Logging_Measurement_Interval"]:1 ?>"/>
</td></tr>

<tr><td>
Pos Rate:
</td><td>
<input name="Logging_Position_Interval" type="text" value="<?php echo $row["Logging_Position_Interval"]?$row["Logging_Position_Interval"]:1 ?>" />
</td></tr>
</table>

<p/>

<table>
<tr><caption>FTP</caption>
<tr><td>
Enabled:
</td><td>
<input name="FTP_Enabled" type="checkbox" <?php echo ($row["FTP_Enabled"]==1?"checked":"") ?>/>
</td></tr>

<tr><td>
FTP To:
</td><td>
<input name="FTP_To" type="text" size="40" value="<?php echo ($Editing?$row["FTP_To"]:"/TCC/BTN/gnsstransfer") ?>"/>
</td></tr>
</table>

<p/>

<table>
<tr><caption>Email</caption>
<tr><td>
Enabled:
</td><td>
<input name="Email_Enabled" type="checkbox" <?php echo ($row["Email_Enabled"]==1?"checked":"") ?>/>
</td></tr>

<tr><td>
Email To:
</td><td>
<input name="Email_To" type="text" size="50" value="<?php echo ($Editing?$row["Email_To"]:"Geoffrey_Kirk@Trimble.com") ?>"/>

</td></tr>
</table>

<p/>


<table>
<tr><caption>Timed Options</caption>
<tr><td>
Enabled:
</td><td>
<input name="Timed_Enabled" type="checkbox" <?php echo ($row["TIMED_ACTIVE"]==1?"checked":"") ?>/>
</td></tr>

<tr><td>
Minimum:
</td><td>
<input name="Timed_Minimum" type="number" size="10" pattern="\d*" value="<?php echo ($Editing?$row["TIMED_MIN_DELTA"]:"30") ?>"/>
</td></tr>

<tr><td>
Maximum:
</td><td>
<input name="Timed_Maximum" type="number" size="10" pattern="\d*" value="<?php echo ($Editing?$row["TIMED_MAX_DELTA"]:"120") ?>"/>
</td></tr>
</table>
<p/>


<table>
<tr><caption>Radio</caption>
<tr><td>
Check:
</td><td>
<input name="Radio_Enabled" type="checkbox" <?php echo ($row["RadioEnabled"]==1?"checked":""); echo ($Editing?"":"checked") ?>/>
</td></tr>

<tr><td>
On:
</td><td>
<input name="RadioOnOffState" type="checkbox" size="10" <?php echo ($row["RadioOnOffState"]==1?"checked":""); echo ($Editing?"":"checked") ?>/>
</td></tr>

<tr><td>
Radio Band:
</td><td>
<select required name="RadioBand" id="RadioBand">
  <option value="900" <?php echo ($radio_band=="900"?"selected":""); echo ($Editing?"":"selected") ?>>900 MHz</option>
  <option value="450" <?php echo ($radio_band=="450"?"selected":""); ?>>450 MHz</option>
  <option value="combo" <?php echo ($radio_band=="combo"?"selected":""); ?>>450/900 Combo</option>
</select>
</td></tr>

<tr><td>
Operation Mode:
</td><td>

<select required name="RadioMode">
  <option value="RadioModeBaseW4Repeater" <?php echo (!empty($row) && in_array($row["RadioMode"], array("RadioModeBaseW4Repeater", "RadioModeBase"), true)?"selected":""); ?>>Base with 4 Repeaters</option>
  <option value="RadioModeBaseW0Repeater" <?php echo (!empty($row) && $row["RadioMode"]=="RadioModeBaseW0Repeater"?"selected":""); ?>>Base with 0 Repeaters</option>
  <option value="RadioModeBaseW1Repeater" <?php echo (!empty($row) && $row["RadioMode"]=="RadioModeBaseW1Repeater"?"selected":""); ?>>Base with 1 Repeaters</option>
  <option value="RadioModeBaseW2Repeater" <?php echo (!empty($row) && $row["RadioMode"]=="RadioModeBaseW2Repeater"?"selected":""); ?>>Base with 2 Repeaters</option>
  <option value="RadioModeRover" <?php echo (!empty($row) && $row["RadioMode"]=="RadioModeRover"?"selected":""); echo ($Editing?"":"selected") ?>>Rover</option>
  <option value="RadioModeRepeater1" <?php echo (!empty($row) && $row["RadioMode"]=="RadioModeRepeater1"?"selected":""); ?>>Repeater 1</option>
  <option value="RadioModeRepeater2" <?php echo (!empty($row) && $row["RadioMode"]=="RadioModeRepeater2"?"selected":""); ?>>Repeater 2</option>
  <option value="RadioModeRepeater3" <?php echo (!empty($row) && $row["RadioMode"]=="RadioModeRepeater3"?"selected":""); ?>>Repeater 3</option>
  <option value="RadioModeRepeater4" <?php echo (!empty($row) && $row["RadioMode"]=="RadioModeRepeater4"?"selected":""); ?>>Repeater 4</option>
</select>

</td></tr>

<tr class="radio-900-field"><td>
Network Number (900 MHz):
</td><td>
<input name="RadioNetworkNumber" type="number" min="1" max="40" step="1" value="<?php echo h($radio_network_number); ?>">
</td></tr>

<tr class="radio-450-field"><td>
Frequency (450 MHz):
</td><td>
<input name="RadioFrequency" type="number" min="403" max="473" step="0.001" size="12" style="width: 11ch; min-width: 11ch;" value="<?php echo h($radio_frequency); ?>">
</td></tr>

<tr class="radio-450-field"><td>
Active Channel Spacing (450 MHz):
</td><td>
<select name="RadioActiveChanSpacing">
  <option value="12.5" <?php echo ((string)$radio_active_chan_spacing === "12.5"?"selected":""); ?>>12.5 kHz</option>
  <option value="25" <?php echo ((string)$radio_active_chan_spacing === "25" || (string)$radio_active_chan_spacing === "25.0"?"selected":""); ?>>25 kHz</option>
</select>
</td></tr>

<tr class="radio-450-field"><td>
Wireless Mode (450 MHz):
</td><td>
<select name="RadioWirelessMode">
<?php foreach ($radio_wireless_modes as $mode_id => $mode_label) {
   $mode_display = gnss_radio_wireless_mode_display_name($mode_id, $radio_wireless_modes, $radio_wireless_xml_names);
?>
  <option value="<?php echo h($mode_id); ?>" <?php echo ((string)$radio_wireless_mode === (string)$mode_id?"selected":""); ?>><?php echo h($mode_display); ?></option>
<?php } ?>
</select>
</td></tr>
</table>

<script>
$(function() {
   function updateReceiverLink() {
      var addr = $("#Address").val();
      var port = $("#Port").val() || "80";
      var scheme = $("#UseHTTPS").is(":checked") ? "https" : "http";
      if (addr) {
         var url = scheme + "://" + addr + ":" + port;
         $("#receiver-link").attr("href", url).text(url).show();
      } else {
         $("#receiver-link").hide();
      }
   }
   function updateVerifyTlsField() {
      var httpsOn = $("#UseHTTPS").is(":checked");
      $(".verify-tls-field").toggle(httpsOn);
      if (!httpsOn) {
         $("#VerifyTLS").prop("checked", false);
      }
   }
   $("#Address, #Port, #UseHTTPS").on("input change", updateReceiverLink);
   $("#UseHTTPS").on("change", updateVerifyTlsField);
   updateReceiverLink();
   updateVerifyTlsField();

   var link = $("#receiver-link");
   if (link.is(":visible") && link.attr("href") && link.attr("href") !== "#") {
      link.focus();
   }

   var comboReceiverTypes = {"191": true, "193": true, "329": true};
   function updateRadioBandFields() {
      var band = $("#RadioBand").val();
      $(".radio-900-field").toggle(band === "900" || band === "combo");
      $(".radio-450-field").toggle(band === "450" || band === "combo");
   }
   function syncRadioBandForReceiverType() {
      var rx = $("select[name=Receiver_Type]").val();
      if (comboReceiverTypes[rx]) {
         $("#RadioBand").val("combo");
      } else if ($("#RadioBand").val() === "combo") {
         $("#RadioBand").val("900");
      }
      updateRadioBandFields();
   }
   $("#RadioBand").on("change", function() {
      var rx = $("select[name=Receiver_Type]").val();
      if (comboReceiverTypes[rx] && $("#RadioBand").val() !== "combo") {
         $("#RadioBand").val("combo");
      }
      updateRadioBandFields();
   });
   $("select[name=Receiver_Type]").on("change", syncRadioBandForReceiverType);
   $("form[name=input]").on("submit", function() {
      var rx = $("select[name=Receiver_Type]").val();
      if (comboReceiverTypes[rx]) {
         $("#RadioBand").val("combo");
      }
   });
   syncRadioBandForReceiverType();
});
</script>

<p/>
<p/>

<table>
<tr><caption>Base Follow</caption>
<tr><td>
Base Follow:
</td><td>

<select required name="BaseFollow">
  <option value="0" <?php echo ($row["BASEFOLLOW"]=="0"?"selected":""); ?>>Unknown</option>
  <option value="1" <?php echo ($row["BASEFOLLOW"]=="1"?"selected":""); echo ($Editing?"":"selected") ?>>Disabled</option>
  <option value="2" <?php echo ($row["BASEFOLLOW"]=="2"?"selected":""); ?>>Add Signals</option>
  <option value="3" <?php echo ($row["BASEFOLLOW"]=="3"?"selected":""); ?>>Standard</option>
  <option value="4" <?php echo ($row["BASEFOLLOW"]=="4"?"selected":""); ?>>Minimum Signals</option>
</select>

</td></tr>
</table>
<p/>

<p/>
<table>
<tr><caption>DynDNS Check</caption></tr>
<tr><td>
Enabled:
</td><td>
<input name="DynDNS_Enabled" type="checkbox" <?php echo (isset($row["DynDNS_Enabled"]) && $row["DynDNS_Enabled"]==1?"checked":"") ?>/>
</td></tr>

<tr><td>
Hostname:
</td><td>
<input name="DynDNS_Host" type="text" size="40" value="<?php echo (isset($row["DynDNS_Host"])?$row["DynDNS_Host"]:"") ?>"/>
</td></tr>
</table>


<p/>
<table>
<tr><caption>NTRIP Client</caption></tr>
<?php for ($i=1; $i<=3; $i++) { ?>
<tr><td>
Client <?php echo $i; ?> Enabled:
</td><td>
<input name="NTRIP_Client_<?php echo $i; ?>_Enabled" type="checkbox" <?php echo (isset($row["NTRIP_Client_${i}_Enabled"]) && $row["NTRIP_Client_${i}_Enabled"]==1?"checked":"") ?>/>
</td></tr>
<tr><td>
Mountpoint <?php echo $i; ?>:
</td><td>
<input name="NTRIP_Client_<?php echo $i; ?>_Mount" type="text" value="<?php echo isset($row["NTRIP_Client_${i}_Mount"])?$row["NTRIP_Client_${i}_Mount"]:"" ?>"/>
</td></tr>
<?php } ?>
</table>

<p/>
<table>
<tr><caption>NTRIP Server</caption></tr>
<?php for ($i=1; $i<=3; $i++) { ?>
<tr><td>
Server <?php echo $i; ?> Enabled:
</td><td>
<input name="NTRIP_Server_<?php echo $i; ?>_Enabled" type="checkbox" <?php echo (isset($row["NTRIP_Server_${i}_Enabled"]) && $row["NTRIP_Server_${i}_Enabled"]==1?"checked":"") ?>/>
</td></tr>
<tr><td>
Mountpoint <?php echo $i; ?>:
</td><td>
<input name="NTRIP_Server_<?php echo $i; ?>_Mount" type="text" value="<?php echo isset($row["NTRIP_Server_${i}_Mount"])?$row["NTRIP_Server_${i}_Mount"]:"" ?>"/>
</td></tr>
<tr><td>
Format <?php echo $i; ?>:
</td><td>
<select name="NTRIP_Server_<?php echo $i; ?>_Format">
  <option value="CMRx" <?php echo (isset($row["NTRIP_Server_${i}_Format"]) && $row["NTRIP_Server_${i}_Format"]=="CMRx")?"selected":"" ?>>CMRx</option>
  <option value="CMR" <?php echo (isset($row["NTRIP_Server_${i}_Format"]) && $row["NTRIP_Server_${i}_Format"]=="CMR")?"selected":"" ?>>CMR</option>
  <option value="CMRp" <?php echo (isset($row["NTRIP_Server_${i}_Format"]) && $row["NTRIP_Server_${i}_Format"]=="CMRp")?"selected":"" ?>>CMR+</option>
  <option value="RTCM" <?php echo (isset($row["NTRIP_Server_${i}_Format"]) && $row["NTRIP_Server_${i}_Format"]=="RTCM")?"selected":"" ?>>RTCM V2</option>
  <option value="RTCM_V3" <?php echo (isset($row["NTRIP_Server_${i}_Format"]) && $row["NTRIP_Server_${i}_Format"]=="RTCM_V3")?"selected":"" ?>>RTCM V3</option>
</select>
</td></tr>
<?php } ?>
</table>

<p/>
<table>
<tr><caption>NTRIP Caster</caption></tr>
<?php for ($i=1; $i<=3; $i++) { ?>
<tr><td>
Caster <?php echo $i; ?> Enabled:
</td><td>
<input name="NTRIP_Caster_<?php echo $i; ?>_Enabled" type="checkbox" <?php echo (isset($row["NTRIP_Caster_${i}_Enabled"]) && $row["NTRIP_Caster_${i}_Enabled"]==1?"checked":"") ?>/>
</td></tr>
<tr><td>
Mountpoint <?php echo $i; ?>:
</td><td>
<input name="NTRIP_Caster_<?php echo $i; ?>_Mount" type="text" value="<?php echo isset($row["NTRIP_Caster_${i}_Mount"])?$row["NTRIP_Caster_${i}_Mount"]:"" ?>"/>
</td></tr>
<tr><td>
Format <?php echo $i; ?>:
</td><td>
<select name="NTRIP_Caster_<?php echo $i; ?>_Format">
  <option value="CMRx" <?php echo (isset($row["NTRIP_Caster_${i}_Format"]) && $row["NTRIP_Caster_${i}_Format"]=="CMRx")?"selected":"" ?>>CMRx</option>
  <option value="CMR" <?php echo (isset($row["NTRIP_Caster_${i}_Format"]) && $row["NTRIP_Caster_${i}_Format"]=="CMR")?"selected":"" ?>>CMR</option>
  <option value="CMRp" <?php echo (isset($row["NTRIP_Caster_${i}_Format"]) && $row["NTRIP_Caster_${i}_Format"]=="CMRp")?"selected":"" ?>>CMR+</option>
  <option value="RTCM" <?php echo (isset($row["NTRIP_Caster_${i}_Format"]) && $row["NTRIP_Caster_${i}_Format"]=="RTCM")?"selected":"" ?>>RTCM V2</option>
  <option value="RTCM_V3" <?php echo (isset($row["NTRIP_Caster_${i}_Format"]) && $row["NTRIP_Caster_${i}_Format"]=="RTCM_V3")?"selected":"" ?>>RTCM V3</option>
</select>
</td></tr>
<?php } ?>
</table>
<p/>


</table>
<p/>

<?php
if ($Editing && !$DUP) {
   echo '<input type="submit" value="Edit GNSS Receiver" />';
   }
else {
   echo '<input type="submit" value="Add a GNSS Receiver" />';
   }
echo '<p/>';

echo '<a href="Receiver_List.php?User_ID='. $_REQUEST["User_ID"].'">Back</a>';

if ($Editing) {
   $db->close();
   }
?>

</form>
</div>
</div>
</div>
</body>
</html>
