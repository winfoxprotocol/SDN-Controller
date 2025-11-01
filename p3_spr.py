from ryu.base import app_manager
from ryu.controller import ofp_event
from ryu.controller.handler import CONFIG_DISPATCHER, MAIN_DISPATCHER
from ryu.controller.handler import set_ev_cls
from ryu.ofproto import ofproto_v1_3
from ryu.lib.packet import packet
from ryu.lib.packet import ethernet
from ryu.lib.packet import ether_types
from ryu.topology import event
from ryu.topology.api import get_switch, get_link
import networkx as nx
import json
import os


class ShortestPathRouting(app_manager.RyuApp):
    OFP_VERSIONS = [ofproto_v1_3.OFP_VERSION]

    def __init__(self, *args, **kwargs):
        super(ShortestPathRouting, self).__init__(*args, **kwargs)
        self.topology_api_app = self
        self.graph = nx.DiGraph()
        self.host_location = {}  # mac -> (switch, port)
        self.switch_info = {}
        self.link_info = {}
        self.datapath_registry = {}
        self.topo_ready = False
        
        # bandwidth stuff
        self.bw_config = {}
        self.default_bw = 10
        self._read_config('topology_config.json')
        
        self.logger.info("Shortest Path Routing Controller initialized")

    def _read_config(self, cfg_file):
        """Read bandwidth config from json"""
        try:
            # check current dir
            if not os.path.exists(cfg_file):
                script_path = os.path.dirname(os.path.abspath(__file__))
                cfg_file = os.path.join(script_path, cfg_file)
            
            with open(cfg_file, 'r') as f:
                data = json.load(f)
            
            # process links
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

        # table miss flow
        self._setup_default_flow(dp)

    def _setup_default_flow(self,dp):
        """Setup default flow to controller"""
        proto = dp.ofproto
        parse = dp.ofproto_parser
        
        match_any = parse.OFPMatch()
        to_controller = [parse.OFPActionOutput(proto.OFPP_CONTROLLER,
                                          proto.OFPCML_NO_BUFFER)]
        self._push_rule(dp, 0, match_any, to_controller)

    def _push_rule(self, dp, prio, match_obj, action_lst, 
                   buf_id=None, idle_sec=0, hard_sec=0):
        """Push flow rule to datapath"""
        proto = dp.ofproto
        parse = dp.ofproto_parser

        inst_list = [parse.OFPInstructionActions(proto.OFPIT_APPLY_ACTIONS,
                                             action_lst)]
        
        if buf_id:
            flow = parse.OFPFlowMod(datapath=dp, buffer_id=buf_id,
                                    priority=prio, match=match_obj,
                                    instructions=inst_list,
                                    idle_timeout=idle_sec,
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
        self._check_topology_ready()

    @set_ev_cls(event.EventLinkAdd)
    def link_add_handler(self, ev):
        lnk = ev.link
        src_info = lnk.src
        dst_info = lnk.dst
    
        self.link_info[(src_info.dpid, dst_info.dpid)] = (src_info.port_no, dst_info.port_no)
    
        # get capacity
        capacity = self._fetch_bandwidth(src_info.dpid, dst_info.dpid)
    
        # compute weight (inverse of capacity)
        if capacity > 0:
            wt = 1.0 / capacity
        else:
            wt = 1.0
    
        # add to graph
        self.graph.add_edge(src_info.dpid, dst_info.dpid, 
                           port=src_info.port_no, weight=wt)
    
        self.logger.info("Link discovered: s%s (port %s) -> s%s (port %s), BW=%s Mbps, weight=%.3f",
                        src_info.dpid, src_info.port_no, dst_info.dpid, dst_info.port_no, 
                        capacity, wt)
        self._check_topology_ready()
    
    def _check_topology_ready(self):
        """Check if we have enough topology info"""
        if len(self.switch_info) > 0 and len(self.link_info) > 0:
            self.topo_ready = True
            self.logger.info("Topology ready: %s switches, %s links",
                           len(self.switch_info), len(self.link_info))

    def _fetch_bandwidth(self, sw1, sw2):
        """Get link bandwidth from config"""
        capacity = self.bw_config.get((sw1, sw2), self.default_bw)
        return capacity
    
    def find_route(self, src_sw, dst_sw):
        """Find shortest path using dijkstra"""
        try:
            if src_sw == dst_sw:
                return [src_sw]
            
            route = nx.shortest_path(self.graph, src_sw, dst_sw, weight='weight')
            self.logger.info("    Path found: %s", ' -> '.join(['s'+str(x) for x in route]))
            return route
        except nx.NetworkXNoPath:
            self.logger.warning("    No path found between s%s and s%s", src_sw, dst_sw)
            return None
        except Exception as ex:
            self.logger.error("    Error calculating path: %s", str(ex))
            return None

    def deploy_path(self, route, src_addr, dst_addr, entry_port):
        """Deploy flows along calculated path"""
        try:
            for idx in range(len(route)):
                sw_id = route[idx]
                dp = self.datapath_registry.get(sw_id)
                
                if not dp:
                    self.logger.error("      Datapath s%s not found", sw_id)
                    return False

                proto = dp.ofproto
                parse = dp.ofproto_parser

                # figure out output port
                if idx < len(route) - 1:
                    # intermediate hop
                    next_sw = route[idx + 1]
                    egress_port = self.graph[sw_id][next_sw]['port']
                else:
                    # final hop
                    sw_hosts = self.host_location.get(sw_id, {})
                    if dst_addr in sw_hosts:
                        egress_port = sw_hosts[dst_addr]
                    else:
                        self.logger.error("      Destination port not found on s%s", sw_id)
                        return False

                # forward flow
                fwd_match = parse.OFPMatch(eth_dst=dst_addr)
                fwd_action = [parse.OFPActionOutput(egress_port)]
                self._push_rule(dp, 10, fwd_match, fwd_action,
                            idle_sec=30, hard_sec=60)
                self.logger.info("      Flow installed on s%s: eth_dst=%s -> port %s",
                               sw_id, dst_addr, egress_port)

                # reverse flow
                if idx == 0:
                    # first switch uses entry port
                    rev_match = parse.OFPMatch(eth_dst=src_addr)
                    rev_action = [parse.OFPActionOutput(entry_port)]
                elif idx > 0:
                    # other switches use port to previous
                    prev_sw = route[idx - 1]
                    rev_port = self.graph[sw_id][prev_sw]['port']
                    rev_match = parse.OFPMatch(eth_dst=src_addr)
                    rev_action = [parse.OFPActionOutput(rev_port)]
                
                self._push_rule(dp, 10, rev_match, rev_action,
                            idle_sec=30, hard_sec=60)
                self.logger.info("      Reverse flow installed on s%s: eth_dst=%s -> port %s",
                               sw_id, src_addr, rev_action[0].port)

            return True
        except Exception as ex:
            self.logger.error("      Error installing path: %s", str(ex))
            return False

    @set_ev_cls(ofp_event.EventOFPPacketIn, MAIN_DISPATCHER)
    def packet_in_handler(self, ev):
        """Handle incoming packets"""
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

        # learn mac location
        if sw_id not in self.host_location:
            self.host_location[sw_id] = {}
        
        if src_addr not in self.host_location[sw_id]:
            self.host_location[sw_id][src_addr] = ingress_port
            self.logger.info("  Learned: MAC %s is on s%s port %s", 
                           src_addr, sw_id, ingress_port)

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
                self._push_rule(dp, 10, local_match, action_lst,
                              idle_sec=30, hard_sec=60)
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
                        if self.deploy_path(route, src_addr, dst_addr, ingress_port):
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

        # output packet
        self._send_packet(dp, mesg, ingress_port, action_lst, proto)
        self.logger.info("  Packet sent")

    def _locate_host(self, mac_addr, current_sw):
        """Find which switch and port has this MAC"""
        # check current switch first
        if mac_addr in self.host_location.get(current_sw, {}):
            return current_sw, self.host_location[current_sw][mac_addr]
        
        # check other switches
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
