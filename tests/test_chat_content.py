"""Synthetic protocol pollution samples; no accounts, files or network access."""
from pathlib import Path
import json
import sys
import unittest
from unittest.mock import patch
from xml.sax.saxutils import escape

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
import chat_content as content


class ChatContentTests(unittest.TestCase):
    def parse(self, source, message_type):
        original = source
        result = content.parse_message_content(source, message_type)
        self.assertEqual(source, original)
        self.assertEqual(set(result), {"content_text", "content_format", "content_parse_status", "content_fields"})
        return result

    def parse_group(self, source, message_type, sender):
        original = source
        result = content.parse_message_content(source, message_type, group_sender_evidence=sender)
        self.assertEqual(source, original)
        return result

    def test_group_sender_prefix_is_split_once_for_text_and_media(self):
        plain = 'groupmate:\n你好，这里还有 wxid_000:显示代码\n第二行'
        parsed = self.parse_group(plain, 1, 'groupmate')
        self.assertEqual(parsed['content_text'], '你好，这里还有 wxid_000:显示代码\n第二行')
        self.assertEqual(parsed['content_fields'], {'group_sender_protocol_prefix': 'groupmate'})
        media = 'groupmate:\n<msg><img aeskey="secret"/></msg>'
        parsed = self.parse_group(media, 3, 'groupmate')
        self.assertEqual(parsed['content_text'], '[图片]')
        self.assertEqual(parsed['content_fields']['group_sender_protocol_prefix'], 'groupmate')
        self.assertEqual(parsed['content_parse_status'], 'ok')

    def test_group_sender_prefix_requires_exact_match_and_single_line(self):
        for source, sender in (
            ('wxid_other:正文', 'groupmate'),
            ('groupmate:inline 用户文字\n第二行', 'groupmate'),
            ('groupmate 正文', 'groupmate'),
            ('groupmate:正文没有换行', 'groupmate'),
            ('groupmate\r\n缺冒号', 'groupmate'),
            ('前缀\ngroupmate:不是首行', 'groupmate'),
        ):
            with self.subTest(source=source):
                parsed = self.parse_group(source, 1, sender)
                self.assertEqual(parsed['content_text'], source)
                self.assertNotIn('group_sender_protocol_prefix', parsed['content_fields'])

    def test_group_media_prefix_supports_ascii_identity_and_crlf(self):
        source = 'qa.group.member:\r\n<msg><appmsg><type>57</type><title>引用</title>' \
                 '<refermsg><type>1</type><displayname>小林</displayname>' \
                 '<content><![CDATA[原文]]></content></refermsg></appmsg></msg>'
        parsed = self.parse_group(source, 49, 'qa.group.member')
        self.assertEqual(parsed['content_text'], '引用\n引用 小林：原文')
        self.assertEqual(parsed['content_fields']['group_sender_protocol_prefix'], 'qa.group.member')

    def test_user_typed_xml_after_prefix_is_not_treated_as_protocol(self):
        source = 'groupmate:\n<b>用户的 XML</b> A < B'
        parsed = self.parse_group(source, 1, 'groupmate')
        self.assertEqual(parsed['content_text'], '<b>用户的 XML</b> A < B')
        self.assertEqual(parsed['content_format'], 'text')
        self.assertEqual(parsed['content_fields'], {'group_sender_protocol_prefix': 'groupmate'})

    def test_group_prefix_keeps_leading_carriage_return_and_nested_literal(self):
        source = 'groupmate:\r\n\r一行正文\n<自定义>literal</自定义>'
        parsed = self.parse_group(source, 1, 'groupmate')
        self.assertEqual(parsed['content_text'], '\r一行正文\n<自定义>literal</自定义>')
        self.assertEqual(parsed['content_fields'], {'group_sender_protocol_prefix': 'groupmate'})

    def test_voip_bubble_keeps_display_duration_and_withholds_protocol_fields(self):
        source = ('<voipmsg type="VoIPBubbleMsg"><VoIPBubbleMsg>'
                  '<msg><![CDATA[通话时长 00:08]]></msg><room_type>1</room_type>'
                  '<red_dot>false</red_dot><roomid>900000001</roomid><roomkey>private-key</roomkey>'
                  '<inviteid>900000002</inviteid><msg_type>100</msg_type>'
                  '<timestamp>1794623761103</timestamp><identity><![CDATA[private-identity]]></identity>'
                  '<duration>0</duration><inviteid64>900000003</inviteid64><business>1</business>'
                  '<caller_memberid>0</caller_memberid><callee_memberid>1</callee_memberid>'
                  '<force_update>0</force_update></VoIPBubbleMsg></voipmsg>')
        for message_type in (50, 64):
            with self.subTest(message_type=message_type):
                parsed = self.parse(source, message_type)
                self.assertEqual(parsed['content_text'], '通话时长 00:08')
                self.assertEqual(parsed['content_fields'], {'kind': 'call',
                                 'description': '通话时长 00:08', 'duration_ms': 8000})
                self.assertEqual(parsed['content_format'], 'wechat_xml')
                self.assertEqual(parsed['content_parse_status'], 'ok')
                for private_value in ('900000001', '900000002', '900000003', 'private-key',
                                      'private-identity', 'room_type', 'msg_type', 'timestamp'):
                    self.assertNotIn(private_value, repr(parsed))

    def test_voip_call_dispositions_use_the_display_text_without_guessing_enums(self):
        for text in ('已取消', '对方已取消', '已拒绝', '对方已拒绝', '未接听',
                     '对方无应答', '已在其他设备接听', 'Call declined'):
            with self.subTest(text=text):
                source = ('<voipmsg type="VoIPBubbleMsg"><VoIPBubbleMsg><msg><![CDATA[' + text
                          + ']]></msg><msg_type>999</msg_type><duration>900</duration>'
                          '<room_type>999</room_type></VoIPBubbleMsg></voipmsg>')
                parsed = self.parse(source, 50)
                self.assertEqual(parsed['content_text'], text)
                self.assertEqual(parsed['content_fields'], {'kind': 'call', 'description': text})
                self.assertEqual(parsed['content_parse_status'], 'ok')

    def test_voip_known_roots_and_direct_wrappers_have_the_same_human_text(self):
        sources = (
            '<voip><msg>对方无应答</msg><roomid>private-id</roomid></voip>',
            '<voipmsg><msg>对方无应答</msg><roomid>private-id</roomid></voipmsg>',
            '<VoIPBubbleMsg><msg>对方无应答</msg><roomid>private-id</roomid></VoIPBubbleMsg>',
            '<msg><voip><msg>对方无应答</msg><roomid>private-id</roomid></voip></msg>',
            '<msg><voipmsg type="VoIPBubbleMsg"><VoIPBubbleMsg><msg>对方无应答</msg>'
            '<roomid>private-id</roomid></VoIPBubbleMsg></voipmsg></msg>',
        )
        for source in sources:
            for message_type in (50, 64):
                with self.subTest(source=source, message_type=message_type):
                    parsed = self.parse(source, message_type)
                    self.assertEqual(parsed['content_text'], '对方无应答')
                    self.assertEqual(parsed['content_fields'], {'kind': 'call', 'description': '对方无应答'})
                    self.assertEqual(parsed['content_parse_status'], 'ok')

    def test_voip_only_direct_human_fields_and_inline_text_are_readable(self):
        source = ('<voipmsg type="VoIPBubbleMsg"><VoIPBubbleMsg><msg>对方<strong>未接听</strong>'
                  '<private>private-child</private>。</msg><private><msg>private-nested</msg></private>'
                  '</VoIPBubbleMsg></voipmsg>')
        parsed = self.parse(source, 50)
        self.assertEqual(parsed['content_text'], '对方未接听。')
        self.assertEqual(parsed['content_fields'], {'kind': 'call', 'description': '对方未接听。'})
        self.assertNotIn('private-', repr(parsed))

    def test_voip_duration_is_derived_only_from_valid_human_clock_text(self):
        for text, duration in (
            ('通话时长 00:00', 0), ('通话时长 90:08', 5408000),
            ('通话时长 01:02:03', 3723000), ('通话时长 24:00:00', 86400000),
            ('通话时长 01:99', None), ('通话时长 24:00:01', None),
            ('通话时长 01:60:00', None), ('通话时长 -01:00', None),
            ('请查看通话时长 00:08 的示例', None),
        ):
            with self.subTest(text=text):
                source = '<voip><msg>' + text + '</msg><duration>1</duration></voip>'
                parsed = self.parse(source, 50)
                self.assertEqual(parsed['content_text'], text)
                if duration is None:
                    self.assertNotIn('duration_ms', parsed['content_fields'])
                else:
                    self.assertEqual(parsed['content_fields']['duration_ms'], duration)

    def test_voip_without_confirmed_human_fields_has_a_neutral_placeholder(self):
        for source in (
            '<voipmsg type="VoIPBubbleMsg"><VoIPBubbleMsg><roomid>private-id</roomid>'
            '<msg_type>100</msg_type><duration>8</duration></VoIPBubbleMsg></voipmsg>',
            '<voip><private><msg>private-nested</msg></private></voip>',
            '<voipmsg type="VoIPInviteMsg"><VoIPInviteMsg><msg>private-nested</msg>'
            '</VoIPInviteMsg></voipmsg>',
        ):
            with self.subTest(source=source):
                parsed = self.parse(source, 50)
                self.assertEqual(parsed['content_text'], '[通话]')
                self.assertEqual(parsed['content_fields'], {'kind': 'call'})
                self.assertEqual(parsed['content_parse_status'], 'unsupported')

    def test_user_typed_voip_xml_and_unknown_message_roots_remain_literal(self):
        examples = ('<voip><msg>用户贴的 XML</msg></voip>',
                    '<voipmsg type="VoIPBubbleMsg"><VoIPBubbleMsg><msg>用户贴的 XML</msg>'
                    '</VoIPBubbleMsg></voipmsg>',
                    '<VoIPBubbleMsg><msg>用户贴的 XML</msg></VoIPBubbleMsg>')
        for source in examples:
            with self.subTest(source=source):
                parsed = self.parse(source, 1)
                self.assertEqual(parsed['content_text'], source)
                self.assertEqual(parsed['content_format'], 'text')
        for source in ('<custom><voip><msg>不要替换</msg></voip></custom>',
                       '<msg><human>用户贴的 XML</human></msg>',
                       '<msg><![CDATA[<voip><msg>用户代码</msg></voip>]]></msg>',
                       '<msg><!-- <voip><msg>用户代码</msg></voip> --><human>正文</human></msg>'):
            with self.subTest(source=source):
                self.assertEqual(self.parse(source, 50)['content_text'], source)

    def test_malformed_voip_recovers_closed_display_field_without_private_payload(self):
        for source in (
            '<voipmsg type="VoIPBubbleMsg"><VoIPBubbleMsg><msg><![CDATA[通话时长 00:08]]>'
            '</msg><roomid>private-id</roomid>',
            '<msg><voip><msg>对方无应答</msg><roomid>private-id</roomid>',
            '<voip><msg>A < B & C</msg><roomid>private-id</roomid>',
        ):
            with self.subTest(source=source):
                parsed = self.parse(source, 50)
                expected = '通话时长 00:08' if '00:08' in source else (
                    '对方无应答' if '无应答' in source else 'A < B & C')
                self.assertEqual(parsed['content_text'], expected)
                self.assertEqual(parsed['content_parse_status'], 'malformed')
                self.assertNotIn('private-id', repr(parsed))

    def test_malformed_voip_does_not_promote_nested_or_unclosed_fields(self):
        for source in (
            '<voipmsg type="VoIPBubbleMsg"><VoIPBubbleMsg><private><msg>private-nested</msg></private>',
            '<voip><msg><![CDATA[unfinished private-text',
            '<voip><msg>unfinished private-text',
        ):
            with self.subTest(source=source):
                parsed = self.parse(source, 50)
                self.assertEqual(parsed['content_text'], '[通话]')
                self.assertEqual(parsed['content_fields'], {'kind': 'call'})
                self.assertEqual(parsed['content_parse_status'], 'malformed')

    def test_voip_declarations_and_oversize_envelopes_withhold_all_fields(self):
        for source in (
            '<!DOCTYPE voipmsg [<!ENTITY xxe SYSTEM "file:///synthetic/secret">]>'
            '<voipmsg type="VoIPBubbleMsg"><VoIPBubbleMsg><msg>&xxe;</msg></VoIPBubbleMsg></voipmsg>',
            '<voip><msg>' + '字' * content.MAX_XML_CHARS + '</msg></voip>',
        ):
            with self.subTest(source=source[:100]):
                parsed = self.parse(source, 50)
                self.assertEqual(parsed['content_text'], '[通话]')
                self.assertEqual(parsed['content_fields'], {'kind': 'call'})
                self.assertEqual(parsed['content_parse_status'], 'malformed')

    def test_voip_group_prefix_and_source_trailer_use_existing_evidence_rules(self):
        bubble = '<voipmsg type="VoIPBubbleMsg"><VoIPBubbleMsg><msg>已取消</msg></VoIPBubbleMsg></voipmsg>'
        source = 'groupmate:\r\n' + bubble + '\n<msgsource><silence>0</silence></msgsource>'
        parsed = self.parse_group(source, 64, 'groupmate')
        self.assertEqual(parsed['content_text'], '已取消')
        self.assertEqual(parsed['content_fields'], {'kind': 'call', 'description': '已取消',
                         'group_sender_protocol_prefix': 'groupmate', 'protocol_suffixes': ['msgsource']})
        self.assertEqual(parsed['content_parse_status'], 'ok')
        self.assertEqual(self.parse(source, 64)['content_text'], 'groupmate:\r\n' + bubble)

    def test_quoted_voip_protocol_is_readable_without_call_identifiers(self):
        source = ('<msg><appmsg><type>57</type><title>刚才的通话</title><refermsg><type>50</type>'
                  '<content><![CDATA[<voip><msg>通话时长 00:08</msg><roomid>private-id</roomid>'
                  '</voip>]]></content></refermsg></appmsg></msg>')
        parsed = self.parse(source, 49)
        self.assertEqual(parsed['content_text'], '刚才的通话\n引用：通话时长 00:08')
        self.assertEqual(parsed['content_fields']['quote']['content'], '通话时长 00:08')
        self.assertNotIn('private-id', repr(parsed))

    def test_revoke_notice_excludes_message_ids_and_protocol_markup(self):
        source = ('<sysmsg type="revokemsg"><revokemsg><session>synthetic_id</session>'
                  '<newmsgid>99999</newmsgid><replacemsg><![CDATA[“小林”撤回了一条消息\n🙂]]>'
                  '</replacemsg></revokemsg></sysmsg>')
        parsed = self.parse(source, 10002)
        self.assertEqual(parsed["content_text"], '“小林”撤回了一条消息\n🙂')
        self.assertEqual(parsed["content_fields"], {"kind": "system", "system": {"type": "revokemsg"}})
        self.assertEqual(parsed["content_parse_status"], "ok")

    def test_standalone_replacemsg_is_system_only(self):
        source = '<replacemsg><![CDATA[小林撤回了一条消息\n🙂]]></replacemsg>'
        for message_type in (10000, 10002):
            with self.subTest(message_type=message_type):
                parsed = self.parse(source, message_type)
                self.assertEqual(parsed["content_text"], "小林撤回了一条消息\n🙂")
                self.assertEqual(parsed["content_format"], "wechat_xml")
                self.assertEqual(parsed["content_parse_status"], "ok")
                self.assertEqual(parsed["content_fields"], {"kind": "system", "system": {"type": "replacemsg"}})
        parsed = self.parse(source, 1)
        self.assertEqual(parsed["content_text"], source)
        self.assertEqual(parsed["content_format"], "text")

    def test_system_template_uses_human_links_and_member_names(self):
        source = ('<sysmsg type="sysmsgtemplate"><sysmsgtemplate><content_template>'
                  '<template><![CDATA[$actor$邀请$usernames$加入群聊，$unknown$。]]></template>'
                  '<link_list><link name="actor"><plain>你</plain><private>do-not-display</private></link>'
                  '<link name="usernames"><memberlist><member><username>id_1</username><nickname>小王</nickname>'
                  '</member><member><username>id_2</username><nickname>小李</nickname></member></memberlist>'
                  '</link></link_list></content_template></sysmsgtemplate></sysmsg>')
        parsed = self.parse(source, 10000)
        self.assertEqual(parsed["content_text"], "你邀请小王、小李加入群聊，相关内容。")
        self.assertNotIn("id_", parsed["content_text"])

    def test_inline_system_links_keep_names_not_tags_or_unknown_children(self):
        source = '<sysmsg><replacemsg><a href="weixin://profile/id">小王</a>撤回了消息<private>secret</private>。</replacemsg></sysmsg>'
        self.assertEqual(self.parse(source, 10000)["content_text"], "小王撤回了消息。")

    def test_link_extracts_human_fields_without_technical_payload(self):
        source = ('<msg><appmsg appid="internal"><type>5</type><title><![CDATA[文章 A < B & C]]></title>'
                  '<des><![CDATA[第一行\n第二行 🌿]]></des><url>https://example.invalid/?a=1&amp;b=2</url>'
                  '<appattach><aeskey>NEVER-IN-BODY</aeskey></appattach></appmsg></msg>')
        parsed = self.parse(source, 49)
        self.assertEqual(parsed["content_text"], "文章 A < B & C\n第一行\n第二行 🌿")
        self.assertEqual(parsed["content_fields"], {"kind": "link", "app_type": 5, "title": "文章 A < B & C",
                         "description": "第一行\n第二行 🌿", "url": "https://example.invalid/?a=1&b=2"})

    def test_file_has_filename_and_numeric_size_without_attach_xml(self):
        source = '<msg><appmsg><type>6</type><title>报告.pdf</title><appattach><totallen>2048</totallen><attachid>private-id</attachid></appattach></appmsg></msg>'
        parsed = self.parse(source, 49)
        self.assertEqual(parsed["content_text"], "[文件] 报告.pdf")
        self.assertEqual(parsed["content_fields"]["file_name"], "报告.pdf")
        self.assertEqual(parsed["content_fields"]["size"], 2048)
        for size_markup in ('<totallen>22222</totallen>', '<filemsg><totallen>1048576</totallen></filemsg>'):
            source = '<msg><appmsg><type>6</type><title>报告.pdf</title>' + size_markup + '</appmsg></msg>'
            parsed = self.parse(source, 49)
            self.assertEqual(parsed["content_fields"]["size"], 22222 if '22222' in size_markup else 1048576)
        source = '<msg><appmsg><type>6</type><title>报告.pdf</title><appattach><totallen>invalid</totallen><size>200</size></appattach></appmsg></msg>'
        self.assertEqual(self.parse(source, 49)["content_fields"]["size"], 200)

    def test_quote_is_structured_and_nested_protocol_is_interpreted(self):
        source = ('<msg><appmsg><type>57</type><title>我也觉得不错</title><refermsg><type>49</type>'
                  '<displayname>小林</displayname><content><![CDATA[<msg><appmsg><type>5</type>'
                  '<title>原文章</title><url>https://example.invalid/</url></appmsg></msg>]]></content>'
                  '<svrid>999</svrid></refermsg></appmsg></msg>')
        parsed = self.parse(source, 49)
        quote = parsed["content_fields"]["quote"]
        self.assertEqual(quote, {"sender": "小林", "type": 49, "content": "原文章",
                                "content_fields": {"kind": "link", "app_type": 5,
                                                   "title": "原文章", "url": "https://example.invalid/"}})
        self.assertEqual(parsed["content_text"], "我也觉得不错\n引用 小林：原文章")
        self.assertNotIn("<msg>", parsed["content_text"])

    def test_quoted_user_html_is_preserved(self):
        source = '<msg><appmsg><type>57</type><title>这是代码</title><refermsg><type>1</type><content><![CDATA[<b>你好</b> A < B]]></content></refermsg></appmsg></msg>'
        self.assertEqual(self.parse(source, 49)["content_fields"]["quote"]["content"], "<b>你好</b> A < B")
        quoted = '<blockquote>用户代码</blockquote>\n<msgsource><atuserlist>id</atuserlist></msgsource>'
        source = '<msg><appmsg><type>57</type><title>这是代码</title><refermsg><type>1</type><content><![CDATA[' + quoted + ']]></content></refermsg></appmsg></msg>'
        self.assertEqual(self.parse(source, 49)["content_fields"]["quote"]["content"], quoted)

    def test_cdata_code_preserves_literal_tags_and_declaration_examples(self):
        code = '<title>代码</title>\n<!DOCTYPE example>\nA < B & C 🌿'
        source = '<msg><appmsg><type>1</type><title><![CDATA[' + code + ']]></title></appmsg></msg>'
        parsed = self.parse(source, 49)
        self.assertEqual(parsed["content_text"], code)
        self.assertEqual(parsed["content_parse_status"], "ok")
        broken = source.removesuffix('</appmsg></msg>')
        parsed = self.parse(broken, 49)
        self.assertEqual(parsed["content_text"], code)
        self.assertEqual(parsed["content_parse_status"], "malformed")

    def test_media_summaries_drop_cdn_tokens_keys_and_checksums(self):
        samples = [
            (2, '<msg><img aeskey="secret" cdnmidimgurl="private-cdn"/></msg>', "[图片]", "image"),
            (3, '<msg><img aeskey="secret" cdnmidimgurl="private-cdn" md5="private-md5"/></msg>', "[图片]", "image"),
            (34, '<msg><voicemsg voicelength="1500" aeskey="secret"/><voicetrans><transtext>你好\n🙂</transtext></voicetrans></msg>', "[语音 1.5秒]\n你好\n🙂", "voice"),
            (43, '<msg><videomsg playlength="12" cdnvideourl="private-cdn"/></msg>', "[视频 12秒]", "video"),
            (62, '<msg><videomsg playlength="2" cdnvideourl="private-cdn"/></msg>', "[视频 2秒]", "video"),
            (47, '<msg><emoji desc="谢谢" cdnurl="private-cdn" md5="secret"/></msg>', "[表情]\n谢谢", "emoji"),
        ]
        for message_type, source, expected, kind in samples:
            with self.subTest(message_type=message_type):
                parsed = self.parse(source, message_type)
                self.assertEqual(parsed["content_text"], expected)
                self.assertEqual(parsed["content_fields"]["kind"], kind)
                self.assertEqual(parsed["content_parse_status"], "ok")
                self.assertNotIn("secret", repr(parsed))
        self.assertEqual(self.parse(samples[2][1], 34)["content_fields"]["duration_ms"], 1500)
        translation = '<msg><voicemsg voicelength="1000"/><voicetrans transtext="属性转写 🌿"/></msg>'
        self.assertEqual(self.parse(translation, 34)["content_text"], "[语音 1秒]\n属性转写 🌿")

    def test_location_and_contact_extract_only_public_fields(self):
        location = self.parse('<msg><location x="1.28" y="103.8" scale="16" label="街道 12 号" poiname="图书馆" maptype="technical"/></msg>', 48)
        self.assertEqual(location["content_text"], "[位置] 图书馆\n街道 12 号")
        self.assertEqual(location["content_fields"]["location"], {"x": 1.28, "y": 103.8, "scale": 16, "label": "街道 12 号", "poiname": "图书馆"})
        card = self.parse('<msg username="synthetic_user" nickname="小林" sign="每一天 🌿" encryptusername="secret"/>', 42)
        self.assertEqual(card["content_text"], "[名片] 小林\n每一天 🌿")
        self.assertEqual(card["content_fields"]["contact"], {"username": "synthetic_user", "nickname": "小林", "description": "每一天 🌿"})

    def test_media_sizes_use_full_length_then_total_then_thumbnail(self):
        samples = [
            (3, '<img length="1264640" cdnthumblength="4715"/>', 1264640),
            (43, '<videomsg length="262144"/>', 262144),
            (34, '<voicemsg length="2048"><totallen>1024</totallen></voicemsg>', 2048),
            (2, '<img cdnthumblength="4715"><totallen>9000</totallen></img>', 9000),
            (62, '<videomsg cdnthumblength="4715"/>', 4715),
            (3, '<img length="not-numeric" cdnthumblength="1"><totallen>22222</totallen></img>', 22222),
        ]
        for message_type, markup, expected in samples:
            with self.subTest(message_type=message_type, markup=markup):
                parsed = self.parse('<msg>' + markup + '</msg>', message_type)
                self.assertEqual(parsed["content_fields"]["size"], expected)
                self.assertNotIn('length=', parsed["content_text"])

    def test_known_msgsource_trailer_moves_out_of_body(self):
        source = '你好\n第二行 A < B & C\n<msgsource><atuserlist><![CDATA[synthetic_id]]></atuserlist><silence>0</silence></msgsource>'
        parsed = self.parse(source, 1)
        self.assertEqual(parsed["content_text"], "你好\n第二行 A < B & C")
        self.assertEqual(parsed["content_fields"], {"protocol_suffixes": ["msgsource"]})
        self.assertEqual(parsed["content_parse_status"], "ok")
        self.assertEqual(parsed["content_format"], "wechat_xml")

    def test_ambiguous_trailer_and_literal_user_markup_are_not_stripped(self):
        samples = ['A < B & C', '<b>用户的 HTML</b>', '<math><mi>x</mi></math>',
                   '<msg><appmsg><type>5</type><title>用户贴的 XML</title></appmsg></msg>',
                   '这是示例 <msgsource><note>请保留</note></msgsource>',
                   '这是示例 <msgsource><atuserlist>id</atuserlist></msgsource>',
                   '<blockquote>示例\n<msgsource><atuserlist>id</atuserlist></msgsource></blockquote>',
                   '<![CDATA[代码\n<msgsource><atuserlist>id</atuserlist></msgsource>]]>',
                   '```xml\n<msgsource><atuserlist>id</atuserlist></msgsource>',
                   '~~~xml\n<msgsource><atuserlist>id</atuserlist>',
                   '<pre><code>\n<msgsource><atuserlist>id</atuserlist>',
                   '文本<msgsource><atuserlist>id</atuserlist></msgsource>之后仍有正文',
                   '<unknown><title>不要擅自取代整段</title></unknown>']
        for source in samples:
            with self.subTest(source=source):
                self.assertEqual(self.parse(source, 1)["content_text"], source)
        for source in ('<custom>original</custom>', '<html><title>literal</title></html>'):
            self.assertEqual(self.parse(source, 49)["content_text"], source)
        for source in ('<msg><human>用户 XML</human></msg>', '<msg><![CDATA[<appmsg>例子</appmsg>]]></msg>'):
            self.assertEqual(self.parse(source, 49)["content_text"], source)

    def test_unknown_protocol_keeps_neutral_placeholder_and_status(self):
        parsed = self.parse('<msg><appmsg><type>999</type><secret>not-readable</secret></appmsg></msg>', 49)
        self.assertEqual(parsed["content_text"], "[分享消息]")
        self.assertEqual(parsed["content_parse_status"], "unsupported")
        self.assertEqual(parsed["content_fields"]["app_type"], 999)
        notice = self.parse('<sysmsg type="unknown"><technical>secret</technical></sysmsg>', 10002)
        self.assertEqual(notice["content_text"], "[系统消息]")
        self.assertEqual(notice["content_parse_status"], "unsupported")
        source = self.parse('<msgsource><atuserlist>synthetic_id</atuserlist>', 1)
        self.assertEqual(source["content_text"], "[消息来源信息]")
        self.assertEqual(source["content_parse_status"], "malformed")

    def test_malformed_known_envelope_recovers_only_named_human_fields(self):
        source = '<msg><appmsg><type>5</type><title>A < B & C</title><des>第二行🙂</des><aeskey>secret</aeskey>'
        parsed = self.parse(source, 49)
        self.assertEqual(parsed["content_text"], "A < B & C\n第二行🙂")
        self.assertEqual(parsed["content_parse_status"], "malformed")
        for source in ('正文\n<msgsource><atuserlist>id</atuserlist>\n仍有人工后文',
                       '正文\n<msgsource>人类说明<atuserlist>id</atuserlist>',
                       '正文\n<msgsource><unknown>private</unknown><atuserlist>id</atuserlist>'):
            self.assertEqual(self.parse(source, 1)["content_text"], source)
        cdata = '<sysmsg><revokemsg><replacemsg><![CDATA[小林撤回\n🌿]]></replacemsg>'
        self.assertEqual(self.parse(cdata, 10002)["content_text"], "小林撤回\n🌿")
        malformed_trailer = '正文\n<msgsource><atuserlist>synthetic_id</atuserlist>'
        parsed = self.parse(malformed_trailer, 1)
        self.assertEqual(parsed["content_text"], "正文")
        self.assertEqual(parsed["content_parse_status"], "malformed")
        quote = ('<msg><appmsg><type>57</type><title>A & B</title><refermsg><type>1</type>'
                 '<displayname>小林</displayname><content><![CDATA[代码 <b>原文</b>\n🙂]]></content></refermsg>')
        parsed = self.parse(quote, 49)
        self.assertEqual(parsed["content_fields"]["quote"], {"sender": "小林", "content": "代码 <b>原文</b>\n🙂", "type": 1})
        self.assertEqual(parsed["content_text"], "A & B\n引用 小林：代码 <b>原文</b>\n🙂")
        self.assertEqual(parsed["content_parse_status"], "malformed")

    def test_entity_declarations_are_never_expanded_or_resolved(self):
        source = '<!DOCTYPE msg [<!ENTITY xxe SYSTEM "file:///synthetic/secret">]><msg><appmsg><title>&xxe;</title></appmsg></msg>'
        parsed = self.parse(source, 49)
        self.assertEqual(parsed["content_text"], "[分享消息]")
        self.assertEqual(parsed["content_parse_status"], "malformed")
        bomb = '<!DOCTYPE msg [<!ENTITY a "123"><!ENTITY b "&a;&a;&a;">]><msg><appmsg><title>&b;</title></appmsg></msg>'
        self.assertEqual(self.parse(bomb, 49)["content_text"], "[分享消息]")
        self.assertEqual(self.parse(source, 1)["content_text"], source)

    def test_size_depth_and_node_limits_are_bounded(self):
        huge = '<msg><appmsg><title>' + '字' * content.MAX_XML_CHARS + '</title></appmsg></msg>'
        self.assertEqual(self.parse(huge, 49)["content_parse_status"], "malformed")
        self.assertEqual(self.parse(huge, 49)["content_text"], "[分享消息]")
        deep = '<msg><appmsg>' + '<private>' * 80 + 'secret' + '</private>' * 80 + '</appmsg></msg>'
        self.assertEqual(self.parse(deep, 49)["content_parse_status"], "malformed")
        wide = '<msg><appmsg>' + '<private/>' * (content.MAX_XML_NODES + 1) + '</appmsg></msg>'
        self.assertEqual(self.parse(wide, 49)["content_parse_status"], "malformed")

    def test_long_readable_fields_are_complete_for_cache_and_export(self):
        body = ('中文正文 A < B & C\n🌿' * 4000)
        source = '<msg><appmsg><type>1</type><title><![CDATA[' + body + ']]></title></appmsg></msg>'
        parsed = self.parse(source, 49)
        self.assertEqual(parsed["content_text"], body)
        self.assertEqual(parsed["content_fields"]["title"], body)
        quoted = '<msg><appmsg><type>57</type><refermsg><type>1</type><content><![CDATA[' + body + ']]></content></refermsg></appmsg></msg>'
        self.assertEqual(self.parse(quoted, 49)["content_fields"]["quote"]["content"], body)

    def test_adversarial_unclosed_fields_are_scanned_once(self):
        # Count monotonic scans, rather than asserting a machine-dependent time.
        class Counted(str):
            def __new__(cls, value):
                result = super().__new__(cls, value)
                result.calls = 0
                return result

            def find(self, *args):
                self.calls += 1
                return super().find(*args)

        for scale in (16, 256, 4096):
            repeated = Counted('<title>' * scale)
            self.assertEqual(content._fallback_field(repeated, 'title'), '')
            self.assertEqual(repeated.calls, 1)
            literal = Counted('<![CDATA[' * scale)
            self.assertEqual(content._without_literal_regions(literal, comments=True), '')
            self.assertEqual(literal.calls, 1)
            source = '<msg><appmsg><title>' + str(literal)
            parsed = self.parse(source, 49)
            self.assertEqual(parsed["content_parse_status"], "malformed")
            self.assertEqual(parsed["content_text"], '[分享消息]')
        mixed = 'a<![CDATA[literal]]>b<!--comment-->c' * 4096
        self.assertEqual(content._without_literal_regions(mixed, comments=True), 'abc' * 4096)


class ChatRichContentTests(unittest.TestCase):
    """Sharing envelopes are synthetic; derived fields never replace originals."""

    def parse(self, source, message_type=49):
        original = source
        result = content.parse_message_content(source, message_type)
        self.assertEqual(source, original)
        self.assertEqual(set(result), {"content_text", "content_format", "content_parse_status", "content_fields"})
        json.dumps(result, ensure_ascii=False, allow_nan=False)
        return result

    @staticmethod
    def app(subtype, title="", extra=""):
        return f"<msg><appmsg><type>{subtype}</type><title>{escape(title)}</title>{extra}</appmsg></msg>"

    @staticmethod
    def item(datatype, body="", sender="小林", extra=""):
        return (f'<dataitem datatype="{datatype}"><sourcename>{escape(sender)}</sourcename>'
                f'<datadesc>{escape(body)}</datadesc>{extra}</dataitem>')

    @classmethod
    def forward(cls, items, title="讨论记录", encoding="escaped"):
        record = ("<recordinfo><title>内部标题</title><datalist count=\"999\">"
                  + "".join(items) + "</datalist></recordinfo>")
        if encoding == "escaped":
            record = escape(record)
        elif encoding == "double":
            record = escape(escape(record))
        elif encoding == "cdata":
            record = "<![CDATA[" + record.replace("]]>", "]]]]><![CDATA[>") + "]]>"
        return cls.app(19, title, "<recorditem>" + record + "</recorditem>")

    def test_mini_program_subtypes_have_public_identity_and_no_protocol_secrets(self):
        extra = ('<sourcedisplayname>天气助手</sourcedisplayname><des>明天的天气</des>'
                 '<url>https://example.invalid/weather</url><weappinfo><username>gh_synthetic@app</username>'
                 '<pagepath>pages/weather?city=sg</pagepath><appid>private-app-id</appid>'
                 '<aeskey>private-key</aeskey><weappiconurl>https://example.invalid/private-icon</weappiconurl>'
                 '</weappinfo><appattach><cdnattachurl>private-token</cdnattachurl></appattach>')
        for subtype in (33, 36, 44):
            with self.subTest(subtype=subtype):
                result = self.parse(self.app(subtype, "本周天气", extra))
                fields = result["content_fields"]
                self.assertEqual(fields["kind"], "mini_program")
                self.assertEqual(fields["app_name"], "天气助手")
                self.assertEqual(fields["source_name"], "天气助手")
                self.assertEqual(fields["username"], "gh_synthetic@app")
                self.assertEqual(fields["path"], "pages/weather?city=sg")
                self.assertEqual(fields["url"], "https://example.invalid/weather")
                self.assertEqual(result["content_text"], "[小程序] 本周天气\n明天的天气\n天气助手")
                self.assertIn("微信中打开", fields["notice"])
                self.assertEqual(result["content_parse_status"], "ok")
                self.assertNotIn("gh_synthetic", result["content_text"])
                for secret in ("private-app-id", "private-key", "private-icon", "private-token"):
                    self.assertNotIn(secret, repr(result))

    def test_mini_program_uses_only_outer_source_and_title(self):
        source = self.app(36, "我的分享", '<weappinfo><nickname>小店</nickname></weappinfo>'
                          '<private><title>hidden-title</title><appname>hidden-name</appname></private>')
        fields = self.parse(source)["content_fields"]
        self.assertEqual(fields["title"], "我的分享")
        self.assertEqual(fields["app_name"], "小店")
        self.assertNotIn("hidden-", repr(fields))
        self.assertNotIn("path", fields)
        self.assertNotIn("username", fields)

    def test_link_urls_require_explicit_safe_web_scheme_and_preserve_source_name(self):
        for url in ("javascript:alert(1)", "file:///synthetic/file", "weixin://launch/private",
                    "https://name:password@example.invalid/a", "https://example.invalid:99999/",
                    "https://", "https://example.invalid/a\nb", "https://example.invalid/\\secret"):
            with self.subTest(url=url):
                result = self.parse(self.app(5, "文章", "<url>" + escape(url) + "</url>"))
                self.assertNotIn("url", result["content_fields"])
                self.assertEqual(result["content_text"], "文章")
        result = self.parse(self.app(5, "文章", '<url>https://example.invalid/a?q=1&amp;b=2#part</url>'
                                     '<sourcedisplayname>作者专栏</sourcedisplayname>'))
        self.assertEqual(result["content_fields"]["url"], "https://example.invalid/a?q=1&b=2#part")
        self.assertEqual(result["content_fields"]["source_name"], "作者专栏")

    def test_nontext_quote_keeps_structured_mini_program_and_plain_quote_is_compatible(self):
        nested = self.app(33, "商品", "<weappinfo><username>gh_shop@app</username><pagepath>pages/item</pagepath></weappinfo>")
        source = self.app(57, "看看这个", '<refermsg><type>49</type><displayname>小林</displayname>'
                          '<content>' + escape(nested) + '</content><svrid>private-id</svrid></refermsg>')
        result = self.parse(source)
        quote = result["content_fields"]["quote"]
        self.assertEqual(quote["sender"], "小林")
        self.assertEqual(quote["type"], 49)
        self.assertEqual(quote["content"], "[小程序] 商品")
        self.assertEqual(quote["content_fields"]["kind"], "mini_program")
        self.assertNotIn("<appmsg>", result["content_text"])
        self.assertNotIn("private-id", repr(result))
        plain = self.parse(self.app(57, "回复", '<refermsg><type>1</type><content>原文</content></refermsg>'))
        self.assertEqual(plain["content_fields"]["quote"], {"sender": "", "content": "原文", "type": 1})

    def test_unknown_protocol_quote_has_explicit_status_and_never_exposes_payload(self):
        source = self.app(57, "回复", '<refermsg><type>999</type><content>'
                          + escape('<private><aeskey>private-secret</aeskey></private>') + '</content></refermsg>')
        result = self.parse(source)
        self.assertEqual(result["content_fields"]["quote"]["content"], "[引用消息]")
        self.assertEqual(result["content_parse_status"], "unsupported")
        self.assertNotIn("private-secret", repr(result))

    def test_forward_nodes_cdata_and_escaped_payloads_produce_same_readable_entries(self):
        entries = [self.item(1, "第一行 🌿\n第二行"),
                   self.item(5, "分享说明", "小周", '<datatitle>参考文章</datatitle>'
                             '<weburlitem><link>https://example.invalid/article</link></weburlitem>'
                             '<dataitemsource><fromusr>private-user</fromusr></dataitemsource>')]
        records = []
        for encoding in ("node", "escaped", "double", "cdata"):
            result = self.parse(self.forward(entries, encoding=encoding))
            fields = result["content_fields"]
            self.assertEqual(fields["kind"], "forward")
            self.assertEqual(fields["total"], 2)
            self.assertEqual(fields["included_count"], 2)
            self.assertEqual(fields["items_status"], "ok")
            self.assertFalse(fields["truncated"])
            self.assertEqual(fields["items"][0]["sender"], "小林")
            self.assertEqual(fields["items"][0]["content_text"], "第一行 🌿\n第二行")
            self.assertEqual(fields["items"][1]["content_fields"]["url"], "https://example.invalid/article")
            self.assertIn("小周：参考文章", result["content_text"])
            self.assertNotIn("private-user", repr(result))
            self.assertNotIn("recordinfo", repr(result))
            records.append(fields)
        self.assertTrue(all(record == records[0] for record in records))

    def test_nested_forward_recordxml_preserves_other_items_and_partial_type_notice(self):
        nested = "<recordinfo><datalist>" + self.item(1, "内层内容", "小乔") + "</datalist></recordinfo>"
        source = self.forward([self.item(17, "", "小周", "<datatitle>内层记录</datatitle><recordxml>"
                                         + escape(nested) + "</recordxml>"), self.item(999, "尚可阅读", "小林")])
        result = self.parse(source)
        fields = result["content_fields"]
        inner = fields["items"][0]["content_fields"]
        self.assertEqual(inner["kind"], "forward")
        self.assertEqual(inner["items"][0]["content_text"], "内层内容")
        self.assertEqual(fields["items"][1]["content_text"], "尚可阅读")
        self.assertEqual(fields["items_status"], "partial")
        self.assertFalse(fields["truncated"])
        self.assertIn("小乔：内层内容", result["content_text"])
        self.assertIn("暂不能完整解释", fields["notice"])

    def test_embedded_appmsg_forward_item_supports_quote_and_mini_program(self):
        mini = self.app(36, "小程序商品", '<weappinfo><pagepath>pages/item</pagepath></weappinfo>')
        quote = self.app(57, "建议", '<refermsg><type>1</type><displayname>小乔</displayname><content>好主意</content></refermsg>')
        result = self.parse(self.forward([self.item(19, mini), self.item(5, quote)]))
        first, second = result["content_fields"]["items"]
        self.assertEqual(first["content_fields"]["kind"], "mini_program")
        self.assertEqual(second["content_fields"]["kind"], "quote")
        self.assertEqual(second["content_fields"]["quote"]["content"], "好主意")
        self.assertNotIn("<appmsg>", result["content_text"])

    def test_forward_media_types_are_readable_and_explicit_about_unrecovered_attachments(self):
        entries = [self.item(2, "", extra="<datafmt>gif</datafmt><datasize>123</datasize>"),
                   self.item(3), self.item(4), self.item(37), self.item(8, extra="<datatitle>报告.pdf</datatitle>")]
        result = self.parse(self.forward(entries))
        items = result["content_fields"]["items"]
        self.assertEqual([item["content_fields"]["kind"] for item in items], ["image", "voice", "video", "emoji", "file"])
        self.assertEqual(items[0]["content_fields"]["format"], "gif")
        self.assertEqual(items[0]["content_fields"]["size"], 123)
        self.assertEqual(items[-1]["content_text"], "[文件] 报告.pdf")
        self.assertTrue(all("未单独恢复" in item["content_fields"]["notice"] for item in items))

    def test_forward_embedded_voice_interprets_correct_type_without_raw_xml(self):
        voice = '<msg><voicemsg voicelength="1500" aeskey="private-key"/></msg>'
        result = self.parse(self.forward([self.item(3, voice)]))
        item = result["content_fields"]["items"][0]
        self.assertEqual(item["content_fields"]["kind"], "voice")
        self.assertEqual(item["content_fields"]["duration_ms"], 1500)
        self.assertEqual(item["content_text"], "[语音 1.5秒]")
        self.assertNotIn("private-key", repr(result))

    def test_forward_text_item_keeps_user_xml_and_nontext_unknown_xml_is_withheld(self):
        example = '<msg><appmsg><title>用户贴的代码</title></appmsg></msg>'
        secret = '<private><aeskey>private-secret</aeskey></private>'
        result = self.parse(self.forward([self.item(1, example), self.item(3, secret)]))
        first, second = result["content_fields"]["items"]
        self.assertEqual(first["content_text"], example)
        self.assertEqual(second["content_text"], "[转发消息]")
        self.assertNotIn("private-secret", repr(result))
        self.assertEqual(result["content_fields"]["items_status"], "partial")

    def test_missing_and_malformed_forward_details_keep_title_with_explicit_status(self):
        missing = self.parse(self.app(19, "群里的讨论", '<des>两位好友的消息</des>'))
        self.assertEqual(missing["content_fields"]["items_status"], "missing")
        self.assertEqual(missing["content_fields"]["items"], [])
        self.assertIn("群里的讨论", missing["content_text"])
        bad = '<!DOCTYPE recordinfo [<!ENTITY x SYSTEM "file:///synthetic/secret">]><recordinfo>&x;</recordinfo>'
        malformed = self.parse(self.app(19, "保留标题", "<recorditem>" + escape(bad) + "</recorditem>"))
        self.assertEqual(malformed["content_fields"]["items_status"], "malformed")
        self.assertEqual(malformed["content_parse_status"], "malformed")
        self.assertNotIn("file:///", repr(malformed))

    def test_forward_item_budget_is_shared_and_never_claims_omitted_items_do_not_exist(self):
        source = self.forward([self.item(1, "正文" + str(index)) for index in range(content.MAX_FORWARD_ITEMS + 5)])
        result = self.parse(source)
        fields = result["content_fields"]
        self.assertEqual(fields["total"], content.MAX_FORWARD_ITEMS + 5)
        self.assertEqual(fields["included_count"], content.MAX_FORWARD_ITEMS)
        self.assertEqual(fields["items_status"], "limited")
        self.assertTrue(fields["truncated"])
        self.assertNotIn("正文" + str(content.MAX_FORWARD_ITEMS), result["content_text"])
        self.assertIn("原始消息仍保留", fields["notice"])
        self.assertIn("正文" + str(content.MAX_FORWARD_ITEMS), source)

    def test_forward_depth_budget_retains_nested_summaries_and_limit_notice(self):
        record = "<recordinfo><datalist>" + self.item(1, "深处原文") + "</datalist></recordinfo>"
        for _ in range(content.MAX_CONTENT_NESTING + 1):
            record = ("<recordinfo><datalist>" + self.item(17, "", extra="<recordxml>"
                      + record + "</recordxml>") + "</datalist></recordinfo>")
        source = self.app(19, "外层", "<recorditem>" + record + "</recorditem>")
        result = self.parse(source)
        fields = result["content_fields"]
        self.assertTrue(fields["truncated"])
        self.assertEqual(fields["items_status"], "limited")
        self.assertNotIn("深处原文", result["content_text"])
        self.assertIn("深处原文", source)
        self.assertIn("原始消息仍保留", result["content_text"])

    def test_forward_shared_text_and_nested_xml_limits_are_explicit(self):
        source = self.forward([self.item(1, "甲" * 40), self.item(1, "乙" * 40)])
        with patch.object(content, "MAX_FORWARD_TEXT_CHARS", 64):
            result = self.parse(source)
        fields = result["content_fields"]
        self.assertTrue(fields["truncated"])
        self.assertLessEqual(sum(len(item["content_text"]) for item in fields["items"]), 64)
        self.assertIn("乙" * 40, source)
        with patch.object(content, "MAX_NESTED_XML_CHARS", 16):
            result = self.parse(source)
        self.assertEqual(result["content_fields"]["items_status"], "limited")
        self.assertTrue(result["content_fields"]["truncated"])

    def test_malformed_mini_program_and_forward_keep_semantic_kind_without_raw_recovery_payload(self):
        for subtype, kind in ((33, "mini_program"), (19, "forward")):
            source = self.app(subtype, "仍可阅读", '<private>private-secret</private>').removesuffix('</appmsg></msg>')
            result = self.parse(source)
            self.assertEqual(result["content_fields"]["kind"], kind)
            self.assertEqual(result["content_parse_status"], "malformed")
            self.assertIn("仍可阅读", result["content_text"])
            self.assertNotIn("private-secret", repr(result))


if __name__ == "__main__":
    unittest.main()
