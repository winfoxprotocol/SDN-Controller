from ryu.base import app_manager
from ryu.controller import ofp_event
from ryu.controller.handler import CONFIG_DISPATCHER, MAIN_DISPATCHER
from ryu.controller.handler import set_ev_cls
from ryu.ofproto import ofproto_v1_3
from ryu.lib.packet import packet
from ryu.lib.packet import ethernet
from ryu.lib.packet import ether_types
from ryu.lib import hub
from ryu.topology import event
from ryu.topology.api import get_switch, get_link
import networkx as nx
import json
import os


class CongestionAwareRouting(app_manager.RyuApp):
    OFP_VERSIONS = [ofproto_v1_3.OFP_VERSION]

    def __init__(self, *args, **kwargs):
        super(CongestionAwareRouting, self).__init__(*args, **kwargs)
        self.topology_api_app = self
        self.graph = nx.DiGraph()
        self.host_location = {}
        self.switch_info = {}
        self.link_info = {}
        self.datapath_registry = {}
        self.topo_ready = False
        
        # bandwidth and utilization tracking
        self.static_capacity = {}  # capacity in bps
        self.port_statistics = {}  
        self.current_utilization = {}  # 0.0 to 1.0
        self.active_flows = {}  # track flow paths
        
        # config stuff
        self.bw_config = {}
        self.default_bw = 10
        self._read_config('topology_config.json')
        
        # start monitoring
        self.monitor_thread = hub.spawn(self._monitor_loop)
        self.logger.info("Congestion-Aware Routing Controller initialized")

    def _read_config(self, cfg_file):
        """Load topology config"""
        try:
            if not os.path.exists(cfg_file):
                script_path = os.path.dirname(os.path.abspath(__file__))
                cfg_file = os.path.join(script_path, cfg_file)
            
            with open(cfg_file, 'r') as f:
                data = json.load(f)
            
            # parse link info
            for link_entry in data.get('links', []):
                s1 = link_entry['src']
                s2 = link_entry['dst']
                capacity = link_entry['bandwidth']
                self.bw_config[(s1, s2)] = capacity
            
            self.default_bw = data.get('default_bandwidth', 10)
            
            self.logger.info("=" * 60)
            self.logger.info("Topology configuration loaded from: %s", cfg_file)
            self.logger.info("Default bandwidth: %s Mbps", self.default_bw)
            self.logger.info("Configured links: %s", len(data.get('links', [])))
            for link_entry in data.get('links', []):
                self.logger.info("  s%s -> s%s: %s Mbps", 
                               link_entry['src'], link_entry['dst'], link_entry['bandwidth'])
            self.logger.info("=" * 60)
            
        except FileNotFoundError:
            self.logger.warning("Config file not found: %s", cfg_file)
            self.logger.warning("Using default bandwidth: %s Mbps for all links", 
                              self.default_bw)
        except Exception as ex:
            self.logger.error("Error loading config: %s", str(ex))
            self.logger.warning("Using default bandwidth: %s Mbps for all links", 
                              self.default_bw)

    @set_ev_cls(ofp_event.EventOFPSwitchFeatures, CONFIG_DISPATCHER)
    def switch_features_handler(self, ev):
        dp = ev.msg.datapath
        sw_id = dp.id

        self.datapath_registry[sw_id] = dp
        self.logger.info("Switch s%s connected", sw_id)

        # setup table miss
        self._setup_default_flow(dp)

    def _setup_default_flow(self,dp):
        """Install default flow to controller"""
        proto = dp.ofproto
        parse = dp.ofproto_parser
        
        match_any = parse.OFPMatch()
        to_ctrl = [parse.OFPActionOutput(proto.OFPP_CONTROLLER,
                                          proto.OFPCML_NO_BUFFER)]
        self._install_flow_rule(dp, 0, match_any, to_ctrl)

    def _install_flow_rule(self, dp, prio, match_obj, action_lst, 
                           buf_id=None, idle_sec=0, hard_sec=0):
        """Install flow on datapath"""
        proto = dp.ofproto
        parse = dp.ofproto_parser

        inst_list = [parse.OFPInstructionActions(proto.OFPIT_APPLY_ACTIONS,
                                             action_lst)]
        
        if buf_id:
            flow = parse.OFPFlowMod(datapath=dp, buffer_id=buf_id,
                                    priority=prio, match=match_obj,
                                    instructions=inst_list, idle_timeout=idle_sec,
                                    hard_timeout=hard_sec)
        else:
            flow = parse.OFPFlowMod(datapath=dp, priority=prio,
                                    match=match_obj, instructions=inst_list,
                                    idle_timeout=idle_sec,
                                    hard_timeout=hard_sec)
        dp.send_msg(flow)

    @set_ev_cls(event.EventSwitchEnter)
    def switch_enter_handler(self, ev):
        sw = ev.switch
        self.switch_info[sw.dp.id] = sw
        self.graph.add_node(sw.dp.id)
        self.logger.info("Switch s%s discovered", sw.dp.id)
        self._check_topo_state()

    @set_ev_cls(event.EventLinkAdd)
    def link_add_handler(self, ev):
        lnk = ev.link
        src_info = lnk.src
        dst_info = lnk.dst
        
        self.link_info[(src_info.dpid, dst_info.dpid)] = (src_info.port_no, dst_info.port_no)
        
        # fetch capacity
        capacity = self._fetch_bandwidth(src_info.dpid, dst_info.dpid)
        
        # store in bps
        self.static_capacity[(src_info.dpid, src_info.port_no)] = capacity * 1000000
        
        # compute initial weight
        wt = 1.0 / capacity if capacity > 0 else 1.0
        
        self.graph.add_edge(src_info.dpid, dst_info.dpid, 
                           port=src_info.port_no, weight=wt, bandwidth=capacity)
        
        # init utilization
        self.current_utilization[(src_info.dpid, src_info.port_no)] = 0.0
        
        self.logger.info("Link discovered: s%s (port %s) -> s%s (port %s), BW=%s Mbps, weight=%.3f",
                       src_info.dpid, src_info.port_no, dst_info.dpid, dst_info.port_no, 
                       capacity, wt)
        self._check_topo_state()

    def _check_topo_state(self):
        """Check if topology is ready"""
        if len(self.switch_info) > 0 and len(self.link_info) > 0:
            self.topo_ready = True
            self.logger.info("Topology ready: %s switches, %s links",
                           len(self.switch_info), len(self.link_info))

    def _fetch_bandwidth(self, sw1, sw2):
        """Get link capacity from config"""
        capacity = self.bw_config.get((sw1, sw2), self.default_bw)
        return capacity

    def _monitor_loop(self):
        """Monitoring thread for stats"""
        while True:
            for dp in self.datapath_registry.values():
                self._request_port_stats(dp)
            hub.sleep(5)  # poll every 5 sec

    def _request_port_stats(self, dp):
        """Request port stats from switch"""
        proto = dp.ofproto
        parse = dp.ofproto_parser

        req = parse.OFPPortStatsRequest(dp, 0, proto.OFPP_ANY)
        dp.send_msg(req)

    @set_ev_cls(ofp_event.EventOFPPortStatsReply, MAIN_DISPATCHER)
    def port_stats_reply_handler(self, ev):
        """Process port stats and update utilization"""
        body = ev.msg.body
        sw_id = ev.msg.datapath.id

        # store previous for rate calc
        if sw_id not in self.port_statistics:
            self.port_statistics[sw_id] = {}

        for stat in body:
            port_num = stat.port_no
            
            if port_num in [0xfffffffe]:  # skip special ports
                continue

            tx_bytes = stat.tx_bytes
            rx_bytes = stat.rx_bytes
            
            # calc rates if we have previous data
            if port_num in self.port_statistics.get(sw_id, {}):
                prev_stat = self.port_statistics[sw_id][port_num]
                
                # compute delta
                tx_delta = tx_bytes - prev_stat['tx_bytes']
                rx_delta = rx_bytes - prev_stat['rx_bytes']
                
                # time interval is 5 seconds
                time_interval = 5.0
                
                # bytes to bits per second
                tx_rate = (tx_delta * 8) / time_interval
                rx_rate = (rx_delta * 8) / time_interval
                
                # use max of tx/rx
                current_rate = max(tx_rate, rx_rate)
                
                # calculate utilization
                capacity_key = (sw_id, port_num)
                if capacity_key in self.static_capacity:
                    max_capacity = self.static_capacity[capacity_key]
                    if max_capacity > 0:
                        util = current_rate / max_capacity
                        util = min(util, 1.0)  # cap at 100%
                        self.current_utilization[capacity_key] = util
                        
                        if util > 0.1:  # only log significant utilization
                            self.logger.info("Link utilization s%s port %s: %.1f%% (%.2f Mbps / %.2f Mbps)",
                                           sw_id, port_num, util * 100, 
                                           current_rate / 1000000, max_capacity / 1000000)
                        
                        # update graph weights based on utilization
                        self._refresh_edge_weights()
            
            # save current stats
            if sw_id not in self.port_statistics:
                self.port_statistics[sw_id] = {}
            
            self.port_statistics[sw_id][port_num] = {
                'tx_bytes': tx_bytes,
                'rx_bytes': rx_bytes
            }

    def _refresh_edge_weights(self):
        """Update graph edge weights based on current utilization"""
        for (src_sw, dst_sw), (src_port, dst_port) in self.link_info.items():
            util_key = (src_sw, src_port)
            
            if util_key in self.current_utilization:
                util = self.current_utilization[util_key]
                
                # get base bandwidth
                if self.graph.has_edge(src_sw, dst_sw):
                    base_bw = self.graph[src_sw][dst_sw].get('bandwidth', self.default_bw)
                    
                    # weight calculation: prefer less utilized links
                    # weight = (1/bandwidth) * (1 + utilization_factor)
                    util_factor = 1.0 + (util * 5.0)  # heavily penalize high utilization
                    new_weight = (1.0 / base_bw) * util_factor
                    
                    self.graph[src_sw][dst_sw]['weight'] = new_weight

    def find_route(self, src_sw, dst_sw):
        """Find best path using dijkstra with current weights"""
        try:
            if src_sw == dst_sw:
                return [src_sw]
            
            route = nx.shortest_path(self.graph, src_sw, dst_sw, weight='weight')
            self.logger.info("    Path found: %s", ' -> '.join(['s'+str(x) for x in route]))
            
            # log path utilization
            self._log_path_util(route)
            
            return route
        except nx.NetworkXNoPath:
            self.logger.warning("    No path found between s%s and s%s", src_sw, dst_sw)
            return None
        except Exception as ex:
            self.logger.error("    Error calculating path: %s", str(ex))
            return None

    def _log_path_util(self, route):
        """Log utilization along path"""
        for i in range(len(route) - 1):
            src_sw = route[i]
            dst_sw = route[i + 1]
            
            if (src_sw, dst_sw) in self.link_info:
                port = self.link_info[(src_sw, dst_sw)][0]
                util = self.current_utilization.get((src_sw, port), 0.0)
                self.logger.info("    Link s%s->s%s utilization: %.1f%%", 
                               src_sw, dst_sw, util * 100)

    def deploy_path(self, route, src_addr, dst_addr, entry_port):
        """Deploy flows along path"""
        try:
            for idx in range(len(route)):
                sw_id = route[idx]
                dp = self.datapath_registry.get(sw_id)
                
                if not dp:
                    self.logger.error("      Datapath s%s not found", sw_id)
                    return False

                proto = dp.ofproto
                parse = dp.ofproto_parser

                # determine output port
                if idx < len(route) - 1:
                    next_sw = route[idx + 1]
                    egress_port = self.graph[sw_id][next_sw]['port']
                else:
                    # last hop
                    sw_hosts = self.host_location.get(sw_id, {})
                    if dst_addr in sw_hosts:
                        egress_port = sw_hosts[dst_addr]
                    else:
                        self.logger.error("      Destination port not found on s%s", sw_id)
                        return False

                # install forward flow
                fwd_match = parse.OFPMatch(eth_dst=dst_addr)
                fwd_action = [parse.OFPActionOutput(egress_port)]
                self._install_flow_rule(dp, 10, fwd_match, fwd_action,
                            idle_sec=20, hard_sec=40)
                self.logger.info("      Flow installed on s%s: eth_dst=%s -> port %s",
                               sw_id, dst_addr, egress_port)

                # install reverse flow
                if idx == 0:
                    rev_match = parse.OFPMatch(eth_dst=src_addr)
                    rev_action = [parse.OFPActionOutput(entry_port)]
                elif idx > 0:
                    prev_sw = route[idx - 1]
                    rev_port = self.graph[sw_id][prev_sw]['port']
                    rev_match = parse.OFPMatch(eth_dst=src_addr)
                    rev_action = [parse.OFPActionOutput(rev_port)]
                
                self._install_flow_rule(dp, 10, rev_match, rev_action,
                            idle_sec=20, hard_sec=40)
                self.logger.info("      Reverse flow installed on s%s: eth_dst=%s -> port %s",
                               sw_id, src_addr, rev_action[0].port)

            return True
        except Exception as ex:
            self.logger.error("      Error installing path: %s", str(ex))
            return False

    def _remove_flow(self, dp, match_obj):
        """Remove flow from switch"""
        proto = dp.ofproto
        parse = dp.ofproto_parser
        
        mod = parse.OFPFlowMod(
            datapath=dp,
            command=proto.OFPFC_DELETE,
            out_port=proto.OFPP_ANY,
            out_group=proto.OFPG_ANY,
            match=match_obj
        )
        dp.send_msg(mod)

    def check_reroute_needed(self, src_addr, dst_addr):
        """Check if flow needs rerouting due to congestion"""
        flow_id = (src_addr, dst_addr)
        
        if flow_id not in self.active_flows:
            return False
        
        current_route = self.active_flows[flow_id]
        
        # check congestion on current path
        congested = False
        for i in range(len(current_route) - 1):
            sw = current_route[i]
            if (sw, current_route[i+1]) in self.link_info:
                port = self.link_info[(sw, current_route[i+1])][0]
                util = self.current_utilization.get((sw, port), 0.0)
                if util > 0.7:  # 70% threshold
                    congested = True
                    self.logger.info("Congestion detected on s%s port %s: %.2f%%",
                                   sw, port, util * 100)
                    break
        
        if congested:
            # try new path
            src_sw = current_route[0]
            dst_sw = current_route[-1]
            new_route = self.find_route(src_sw, dst_sw)
            
            if new_route and new_route != current_route:
                self.logger.info("Rerouting flow %s->%s: old=%s new=%s",
                               src_addr, dst_addr, 
                               [f"s{s}" for s in current_route],
                               [f"s{s}" for s in new_route])
                
                # delete old flows
                for sw in current_route:
                    if sw in self.datapath_registry:
                        dp = self.datapath_registry[sw]
                        parse = dp.ofproto_parser
                        match_obj = parse.OFPMatch(eth_dst=dst_addr)
                        self._remove_flow(dp, match_obj)
                
                return True
        
        return False

    @set_ev_cls(ofp_event.EventOFPPacketIn, MAIN_DISPATCHER)
    def packet_in_handler(self, ev):
        """Handle packet with congestion awareness"""
        mesg = ev.msg
        dp = mesg.datapath
        proto = dp.ofproto
        parse = dp.ofproto_parser
        ingress_port = mesg.match['in_port']
        sw_id = dp.id

        pkt = packet.Packet(mesg.data)
        eth_hdr = pkt.get_protocols(ethernet.ethernet)[0]

        if eth_hdr.ethertype == ether_types.ETH_TYPE_LLDP:
            return

        src_addr = eth_hdr.src
        dst_addr = eth_hdr.dst

        self.logger.info("PacketIn: dpid=s%s, src=%s, dst=%s, in_port=%s",
                        sw_id, src_addr, dst_addr, ingress_port)

        # learn mac
        if sw_id not in self.host_location:
            self.host_location[sw_id] = {}
        
        if src_addr not in self.host_location[sw_id]:
            self.host_location[sw_id][src_addr] = ingress_port
            self.logger.info("  Learned: MAC %s is on s%s port %s", 
                           src_addr, sw_id, ingress_port)

        # check for rerouting
        self.check_reroute_needed(src_addr, dst_addr)

        # find destination
        dst_sw, dst_port = self._locate_host(dst_addr, sw_id)
        
        action_lst = []

        if dst_sw:
            self.logger.info("  Destination found: MAC %s on s%s port %s", 
                           dst_addr, dst_sw, dst_port)
            
            if dst_sw == sw_id:
                # same switch
                self.logger.info("  Action: Forward to port %s (same switch)", dst_port)
                action_lst = [parse.OFPActionOutput(dst_port)]
                
                # install local flow
                local_match = parse.OFPMatch(eth_dst=dst_addr)
                self._install_flow_rule(dp, 10, local_match, action_lst,
                              idle_sec=20, hard_sec=40)
            else:
                # different switch
                if not self.topo_ready:
                    self.logger.warning("  Action: FLOOD (topology not ready)")
                    action_lst = [parse.OFPActionOutput(proto.OFPP_FLOOD)]
                else:
                    self.logger.info("  Action: Calculate path from s%s to s%s", 
                                   sw_id, dst_sw)
                    route = self.find_route(sw_id, dst_sw)

                    if route:
                        # deploy with congestion awareness
                        if self.deploy_path(route, src_addr, dst_addr, ingress_port):
                            # save active flow
                            self.active_flows[(src_addr, dst_addr)] = route
                            
                            # forward on first hop
                            if len(route) > 1:
                                next_sw = route[1]
                                next_port = self.graph[sw_id][next_sw]['port']
                                action_lst = [parse.OFPActionOutput(next_port)]
                                self.logger.info("  Forwarding to port %s (next hop: s%s)", 
                                               next_port, next_sw)
                            else:
                                action_lst = [parse.OFPActionOutput(dst_port)]
                                self.logger.info("  Forwarding to port %s (destination)", dst_port)
                        else:
                            self.logger.error("  Path installation failed, flooding")
                            action_lst = [parse.OFPActionOutput(proto.OFPP_FLOOD)]
                    else:
                        self.logger.warning("  No path found, flooding")
                        action_lst = [parse.OFPActionOutput(proto.OFPP_FLOOD)]
        else:
            # unknown destination
            self.logger.info("  Destination unknown, flooding")
            action_lst = [parse.OFPActionOutput(proto.OFPP_FLOOD)]

        # send packet
        self._send_packet(dp, mesg, ingress_port, action_lst, proto)
        self.logger.info("  Packet sent")

    def _locate_host(self, mac_addr, current_sw):
        """Find which switch has this MAC"""
        # check current switch
        if mac_addr in self.host_location.get(current_sw, {}):
            return current_sw, self.host_location[current_sw][mac_addr]
        
        # check others
        for sw_id, mac_table in self.host_location.items():
            if mac_addr in mac_table:
                return sw_id, mac_table[mac_addr]
        
        return None, None

    def _send_packet(self, dp, msg, in_p, acts, proto):
        """Send packet out"""
        parse = dp.ofproto_parser
        
        payload = None
        if msg.buffer_id == proto.OFP_NO_BUFFER:
            payload = msg.data

        pkt_out = parse.OFPPacketOut(datapath=dp, buffer_id=msg.buffer_id,
                                  in_port=in_p, actions=acts, data=payload)
        dp.send_msg(pkt_out)
